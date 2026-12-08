# ASP.NET Core OData routing sample

Multiple models served under separate route prefixes. Follow the [upstream project](https://github.com/OData/AspNetCoreOData/tree/main/sample/ODataRoutingSample) to run its service and seed data locally. Use the service URL printed at startup if it differs from the example below. These commands require the running upstream server.

```sh
python -m odatasql capture --service-url http://localhost:5000/v1 --mode check --out build/aspnet-routing/capture
python -m odatasql compile build/aspnet-routing/capture --out build/aspnet-routing/recipe
```
