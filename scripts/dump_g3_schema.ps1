# Dump the schema of every Gaea 3 node from Gaea.Nodes.dll: reflection, plus one new instance of each
# node class (its constructor sets the defaults and ports; nothing is built, no file is touched).
#
#   pwsh scripts/dump_g3_schema.ps1 "C:\Program Files\QuadSpinner\Gaea 3" > schema.json
#   uv run python scripts/compact_g3_schema.py schema.json   # -> src/gaea_mcp/data/g3_node_schema.json
#
# For each class that derives from QuadSpinner.Gaea.Engine.Fx.Node: its JSON "$type", and the public properties
# declared between it and Node (the keys Gaea saves) with their .NET type and, for an enum, its names;
# then a new instance of the class gives the default values and the ports (Name, Type, DisplayName).
param([Parameter(Mandatory = $true)][string]$GaeaPath)

$dll = Join-Path $GaeaPath "Gaea.Nodes.dll"
Set-Location $GaeaPath  # node constructors resolve their dependencies next to Gaea.Nodes.dll
$null = [Reflection.Assembly]::LoadFrom((Join-Path $GaeaPath "Gaea.Engine.dll"))
$asm = [Reflection.Assembly]::LoadFrom($dll)
try { $types = $asm.GetTypes() } catch [Reflection.ReflectionTypeLoadException] { $types = $_.Exception.Types | Where-Object { $_ } }
$baseName = "QuadSpinner.Gaea.Engine.Fx.Node"  # in Gaea.Engine.dll
function Test-Node($t) { $c = $t.BaseType; while ($c) { if ($c.FullName -eq $baseName) { return $true }; $c = $c.BaseType }; $false }
$flags = [Reflection.BindingFlags]"Public,Instance,DeclaredOnly"
$nodes = [ordered]@{}
foreach ($t in ($types | Where-Object { $_.IsClass -and -not $_.IsAbstract -and (Test-Node $_) } | Sort-Object Name)) {
    $params = [ordered]@{}
    $chain = @(); $c = $t
    while ($c -and $c.FullName -ne $baseName) { $chain = @($c) + $chain; $c = $c.BaseType }
    foreach ($k in $chain) {
        foreach ($p in $k.GetProperties($flags)) {
            if (-not ($p.CanRead -and $p.CanWrite -and $p.GetSetMethod())) { continue }
            if ($p.GetCustomAttributes($true) | Where-Object { $_.GetType().Name -eq "JsonIgnoreAttribute" }) { continue }
            $pt = $p.PropertyType
            $u = [Nullable]::GetUnderlyingType($pt); if ($u) { $pt = $u }
            $entry = [ordered]@{ type = $pt.Name }
            $label = $p.CustomAttributes | Where-Object { $_.AttributeType.Name -eq 'NameAttribute' } | Select-Object -First 1
            if ($label) { $entry.label = $label.ConstructorArguments[0].Value }
            if ($pt.IsEnum) { $entry.enum = @([Enum]::GetNames($pt)) }
            if ($pt.Name -in 'Single','Double','Int32') {
                $attr = $p.GetCustomAttributes($true) | Where-Object { $_.GetType().Name -eq "ParameterAttribute" } | Select-Object -First 1
                if ($attr -and $attr.Min -lt $attr.Max) {
                    $entry.range = @([double]$attr.Min, [double]$attr.Max)
                    if ($attr.ParameterType.ToString() -eq 'Seed') { $entry.seed = $true }
                }
            }
            $params[$p.Name] = $entry
        }
    }
    if ($nodes.Contains($t.Name)) { continue }
    $entry = [ordered]@{ json_type = "$($t.FullName), $($asm.GetName().Name)"; params = $params }
    try {
        $node = [Activator]::CreateInstance($t)
        foreach ($key in @($params.Keys)) {
            $value = $node.$key
            if ($null -eq $value) { continue }
            if ($value -is [Enum]) { $params[$key].default = $value.ToString() }
            elseif ($value -is [bool] -or $value -is [int] -or $value -is [string] -or $value -is [byte]) { $params[$key].default = $value }
            elseif ($value -is [single] -or $value -is [double]) { $params[$key].default = [double]$value }
        }
        $entry.version = $node.Version
        $entry.ports = @($node.Ports | ForEach-Object { , @("$($_.Name)", "$($_.Type)", "$($_.DisplayName)") })
    } catch {
        $entry.error = "$($_.Exception.InnerException.Message ?? $_.Exception.Message)"
    }
    $nodes[$t.Name] = $entry
}
$version = (Get-Item (Join-Path $GaeaPath "Gaea.exe")).VersionInfo.FileVersion
[ordered]@{ format = 1; gaea_version = $version; source = "Gaea.Nodes.dll"; nodes = $nodes } | ConvertTo-Json -Depth 8
