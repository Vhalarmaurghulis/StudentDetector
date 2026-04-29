# Test SMS through Ethernet bridge from PowerShell (same AT flow as reader_service.py).
# Usage: .\test_sms_tcp.ps1
#        .\test_sms_tcp.ps1 -Port 5001 -Phone "+639556233442" -Message "Hello"

param(
    [string]$BridgeIp = "192.168.1.110",
    [int]$Port = 5000,
    [string]$Phone = "+639556233442",
    [string]$Message = "Test from PowerShell"
)

$client = New-Object System.Net.Sockets.TcpClient($BridgeIp, $Port)
$stream = $client.GetStream()
$u = [System.Text.Encoding]::UTF8
$cr = [char]13

function Send-Text([string]$s) {
    $b = $u.GetBytes($s)
    $stream.Write($b, 0, $b.Length)
}

Send-Text ("AT+CMGF=1" + $cr)
Start-Sleep -Milliseconds 400
Send-Text ('AT+CMGS="' + $Phone + '"' + $cr)
Start-Sleep -Seconds 1
Send-Text ($Message + $cr)
Start-Sleep -Milliseconds 400
$stream.Write([byte[]]@(0x1A), 0, 1)
Start-Sleep -Seconds 3
$client.Close()
Write-Host "Sent to $Phone via ${BridgeIp}:$Port"
