# Starts the Europe Fire Hotspots MCP server and exposes it via the
# persistent dev tunnel `fires-mcp`. Run this whenever you want to use the
# declarative agent in Microsoft 365 Copilot.
#
#   pwsh -File run.ps1
#
# Leave this window open while testing the agent. Ctrl+C stops the tunnel;
# the server process is stopped automatically on exit.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 1. Start the MCP server (dual-stack loopback on port 8000).
$server = Start-Process -FilePath "python" -ArgumentList "server.py" `
    -WorkingDirectory $PSScriptRoot -PassThru
Write-Host "MCP server started (PID $($server.Id)) on http://localhost:8000"
Start-Sleep -Seconds 3

try {
    # 2. Host the dev tunnel (foreground). Public URL:
    #    https://vc1lcmhl-8000.uks1.devtunnels.ms/mcp/
    devtunnel host fires-mcp
}
finally {
    if (-not $server.HasExited) {
        Stop-Process -Id $server.Id -Force
        Write-Host "MCP server stopped."
    }
}
