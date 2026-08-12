# Pending Scan API Test (PowerShell)

Use this on any Windows machine that can reach your server (`192.168.1.110:5050`).

```powershell
$body = @{
  epc = "E28069150000401A007346A2"
} | ConvertTo-Json

Invoke-RestMethod -Method Post `
  -Uri "http://192.168.1.110:5050/api/pending_scan" `
  -ContentType "application/json" `
  -Body $body
```

## Quick note

- Replace `epc` with any tag value you want to test.
- A successful call should return JSON with `"ok": true`.
