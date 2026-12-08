# TripPin Web API

The service assigns a session URL. Capture succeeds with the assigned root. The compiler currently rejects the Flight/Airline cast on the People navigation binding.

Run from the repository root using PowerShell 7.

```powershell
$root = (Invoke-WebRequest 'https://services.odata.org/V4/TripPinServiceRW/$metadata').BaseResponse.RequestMessage.RequestUri.AbsoluteUri -replace '/\$metadata$', '/'
python -m odatasql capture --service-url "$root" --mode check --out build/trippin/capture
python -m odatasql compile build/trippin/capture --out build/trippin/recipe
```

[Service root](https://services.odata.org/V4/TripPinServiceRW/) · [OData reference services](https://www.odata.org/odata-services/)
