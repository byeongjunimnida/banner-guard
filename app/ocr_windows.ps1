# Windows 내장 OCR(Windows.Media.Ocr)로 이미지 글자를 읽어 JSON으로 출력한다.
# 사용: powershell -NoProfile -File ocr_windows.ps1 -Scales "1,2,3" img1.jpg img2.jpg ...
# 출력: [{"path": ..., "scale": 2, "lines": [{"text": ..., "x":..,"y":..,"w":..,"h":..}], "error": null}, ...]
#   이미지마다 배율별로 한 번씩 읽는다. 배율이 다르면 엔진이 글자를 다르게 분할·인식하므로
#   '서로 다른 판독에서 같은 번호가 나왔는가'를 신뢰도 대용으로 쓸 수 있다 (엔진이 신뢰도를 주지 않음).
# Python 3.15 용 WinRT 바인딩이 없어 PowerShell 5.1(WinRT 지원)을 거쳐 호출한다.
param(
    [string]$Scales = "1",
    [Parameter(ValueFromRemainingArguments = $true)][string[]]$Paths
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$type) {
    $task = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
    $task.Wait() | Out-Null
    $task.Result
}
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
[void][Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new("ko"))
if ($null -eq $engine) { throw "한국어 OCR 엔진을 만들 수 없습니다 (Windows 한국어 언어팩 필요)." }
$maxDim = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension

$scaleList = $Scales.Split(",") | ForEach-Object { [double]::Parse($_, [Globalization.CultureInfo]::InvariantCulture) }
$results = foreach ($p in $Paths) { foreach ($Scale in $scaleList) {
    try {
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync((Resolve-Path $p).Path)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        # 엔진 최대 크기를 넘지 않게 배율 조정
        $s = [Math]::Min($Scale, $maxDim / [Math]::Max($decoder.PixelWidth, $decoder.PixelHeight))
        $tf = [Windows.Graphics.Imaging.BitmapTransform]::new()
        $tf.ScaledWidth = [uint32]($decoder.PixelWidth * $s)
        $tf.ScaledHeight = [uint32]($decoder.PixelHeight * $s)
        $tf.InterpolationMode = [Windows.Graphics.Imaging.BitmapInterpolationMode]::Fant
        $bmp = Await ($decoder.GetSoftwareBitmapAsync(
            [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied,
            $tf, [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation,
            [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $ocr = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $stream.Dispose()
        $lines = foreach ($ln in $ocr.Lines) {
            $r = $ln.Words | ForEach-Object { $_.BoundingRect }
            $x = ($r | Measure-Object X -Minimum).Minimum; $y = ($r | Measure-Object Y -Minimum).Minimum
            $x2 = ($r | ForEach-Object { $_.X + $_.Width } | Measure-Object -Maximum).Maximum
            $y2 = ($r | ForEach-Object { $_.Y + $_.Height } | Measure-Object -Maximum).Maximum
            [ordered]@{ text = $ln.Text; x = $x / $s; y = $y / $s; w = ($x2 - $x) / $s; h = ($y2 - $y) / $s }
        }
        [ordered]@{ path = $p; scale = $Scale; lines = @($lines); error = $null }
    } catch {
        [ordered]@{ path = $p; scale = $Scale; lines = @(); error = $_.Exception.Message }
    }
} }
ConvertTo-Json -InputObject @($results) -Depth 5 -Compress
