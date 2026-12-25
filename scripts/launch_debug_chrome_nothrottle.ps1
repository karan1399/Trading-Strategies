# Launch Debug Chrome for CoinGlass Legend with zero background-tab throttling.
# Keeps BOTH txUEEkvT (Layout_1, 16 assets) and vJPv8Gt3 (Layout_2, 16 assets) streaming live
# even when minimized, occluded, or viewing another tab.
$chrome = "C:\Program Files\Google\Chrome\Application\chrome.exe"
$profile = "C:\Users\SIGMA\chrome_debug_profile"
$argsList = @(
    "--remote-debugging-port=9222",
    "--user-data-dir=`"$profile`"",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
    "--disable-ipc-flooding-protection",
    "https://www.coinglass.com/legend/txUEEkvT",
    "https://www.coinglass.com/legend/vJPv8Gt3",
    "http://localhost:3058/"
)
Start-Process -FilePath $chrome -ArgumentList $argsList
Write-Host "Debug Chrome launched with anti-throttling flags on CDP :9222"
