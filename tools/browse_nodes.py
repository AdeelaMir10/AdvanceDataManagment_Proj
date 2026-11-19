"""Dumps every node of all 16 servers (path, node id, type, writable, value) to a JSON file.
Usage (simulation running):  python tools/browse_nodes.py nodes.json
"""
import asyncio, json, sys
from asyncua import Client, ua
SERVERS = ["AssemblyLine_1","AssemblyLine_2","AssemblyLine_3","Robot_1_Welding","Robot_2_PickPlace","CNC_Machine_1","CNC_Machine_2","QualityStation","AGV_Controller","HVAC_System","PowerMonitor","Warehouse_PLC","InjectionMolding_1","InjectionMolding_2","InjectionMolding_3","MaterialFlow_Controller"]
async def walk(node, path, out):
    for ch in await node.get_children():
        bn = (await ch.read_browse_name()).Name
        nc = await ch.read_node_class()
        p = f"{path}/{bn}"
        if nc == ua.NodeClass.Variable:
            try:
                dv = await ch.read_data_value()
                v = dv.Value.Value; vt = dv.Value.VariantType.name
            except Exception as e: v, vt = f"ERR {e}", "?"
            al = await ch.read_attribute(ua.AttributeIds.UserAccessLevel)
            w = bool(al.Value.Value & 2)
            out.append({"path": p, "nodeid": ch.nodeid.to_string(), "type": vt, "writable": w, "value": v if isinstance(v,(int,float,str,bool,type(None))) else str(v)[:120]})
        elif nc == ua.NodeClass.Object:
            await walk(ch, p, out)
        elif nc == ua.NodeClass.Method:
            out.append({"path": p, "nodeid": ch.nodeid.to_string(), "type": "METHOD"})
async def one(i, name):
    url = f"opc.tcp://localhost:{4840+i}/factory/{name}/"
    async with Client(url) as c:
        root = await c.nodes.objects.get_child(f"2:{name}")
        out = []; await walk(root, "", out)
        return name, out
async def main():
    res = {}
    for i, n in enumerate(SERVERS):
        name, out = await one(i, n); res[name] = out
        print(name, len(out), file=sys.stderr)
    json.dump(res, open(sys.argv[1], "w"), indent=1, default=str)
asyncio.run(main())
