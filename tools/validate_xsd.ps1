<#
.SYNOPSIS
Validates an EDMX document against locally supplied OData schemas offline.
.PARAMETER ModelPath
Path to the EDMX document. Defaults to the catalog example.
.PARAMETER SchemaDirectory
Directory containing the official edm.xsd and edmx.xsd.
#>
param([Parameter(Mandatory)][string]$SchemaDirectory,
      [string]$ModelPath = (Join-Path $PSScriptRoot '..\examples\catalog-v4\metadata.edmx'))
$ErrorActionPreference = 'Stop'
$vendorRoot = Resolve-Path -LiteralPath $SchemaDirectory
$schemas = [System.Xml.Schema.XmlSchemaSet]::new()
$schemas.XmlResolver = $null
[void]$schemas.Add('http://docs.oasis-open.org/odata/ns/edm', (Join-Path $vendorRoot 'edm.xsd'))
[void]$schemas.Add('http://docs.oasis-open.org/odata/ns/edmx', (Join-Path $vendorRoot 'edmx.xsd'))
$schemas.Compile()
$settings = [System.Xml.XmlReaderSettings]::new()
$settings.Schemas = $schemas
$settings.ValidationType = [System.Xml.ValidationType]::Schema
$settings.XmlResolver = $null
$settings.DtdProcessing = [System.Xml.DtdProcessing]::Prohibit
$reader = [System.Xml.XmlReader]::Create((Resolve-Path -LiteralPath $ModelPath).Path, $settings)
try {
    # Validation runs as the reader consumes the document.
    while ($reader.Read()) {}
} finally {
    $reader.Dispose()
}
Write-Output 'OData 4.01 XSD validation passed.'
