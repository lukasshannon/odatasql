# TripPin Web API

The service assigns a session URL. Capture uses the assigned root. The compiler resolves the abbreviated Flight/Airline binding through `Trips/PlanItems` and validates the target origin in SQLite. The offline regression models the published cast and includes a second airline set to exercise rejection of a wrong origin.

Run from the repository root using PowerShell 7.

```powershell
$root = (Invoke-WebRequest 'https://services.odata.org/V4/TripPinServiceRW/$metadata').BaseResponse.RequestMessage.RequestUri.AbsoluteUri -replace '/\$metadata$', '/'
python -m odatasql capture --service-url "$root" --mode check --out build/trippin/capture
python -m odatasql compile build/trippin/capture --out build/trippin/recipe
```

[Service root](https://services.odata.org/V4/TripPinServiceRW/) · [OData reference services](https://www.odata.org/odata-services/)
