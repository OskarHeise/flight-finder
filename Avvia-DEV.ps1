param(
    [ValidateSet('Start', 'Stop', 'Status')] [string]$Action = 'Start',
    [switch]$NoBrowser
)

$project = @{
    Title = 'Flight Finder'
    File = '.venv\Scripts\python.exe'
    Arguments = '"{dir}\dev_server.py"'
    Marker = '{dir}\dev_server.py'
    StopEvent = 'Local\DEV.FlightFinder.Stop'
    Url = 'http://127.0.0.1:8010/'
}

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\..\windows-scripts\control-panel\Projects.ps1"
Invoke-DevProject $project $PSScriptRoot $Action -NoBrowser:$NoBrowser
