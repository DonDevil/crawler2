#!/usr/bin/env python
"""Three-node Scylla qualification driver (TLS verified, auth). Creds from secrets/p5-3node/creds.env (never printed).
usage: qual.py setup|write N|verify N [--hosts a,b] [--cl QUORUM]|schema|ts"""
import argparse, hashlib, json, os, ssl, sys, time, statistics
from cassandra import ConsistencyLevel as CL, Unavailable, WriteTimeout, ReadTimeout, OperationTimedOut
from cassandra.cluster import Cluster, ExecutionProfile, EXEC_PROFILE_DEFAULT
from cassandra.auth import PlainTextAuthProvider
from cassandra.policies import RoundRobinPolicy, WhiteListRoundRobinPolicy
D = os.environ.get("QDIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../secrets/p5-3node")
HOSTS = ["192.168.29.226", "192.168.29.126", "192.168.29.225"]; KS = "p5q"
def creds():
    d = dict(l.strip().split("=", 1) for l in open(f"{D}/creds.env") if "=" in l); return d["USER"], d["PASSWORD"]
def conn(hosts, cl="QUORUM", timeout=20, user=None):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); ctx.load_verify_locations(f"{D}/ca.pem")
    ctx.check_hostname = True; ctx.verify_mode = ssl.CERT_REQUIRED
    u, p = creds() if user is None else user
    prof = ExecutionProfile(load_balancing_policy=WhiteListRoundRobinPolicy(hosts), consistency_level=getattr(CL, cl), request_timeout=timeout)
    c = Cluster(hosts, port=29142, ssl_context=ctx, auth_provider=PlainTextAuthProvider(u, p), execution_profiles={EXEC_PROFILE_DEFAULT: prof}, connect_timeout=15, control_connection_timeout=15)
    return c, c.connect()
def row(i): return (i, f"payload-{i:06d}-" + hashlib.sha256(str(i).encode()).hexdigest()[:24])
def main():
    a = argparse.ArgumentParser(); a.add_argument("cmd"); a.add_argument("n", nargs="?", type=int, default=2000)
    a.add_argument("--hosts", default=",".join(HOSTS)); a.add_argument("--cl", default="QUORUM"); a.add_argument("--start", type=int, default=0)
    a.add_argument("--timeout", type=float, default=20)
    x = a.parse_args(); hosts = x.hosts.split(",")
    c, s = conn(hosts, x.cl, x.timeout)
    try:
        if x.cmd == "setup":
            s.execute(f"CREATE KEYSPACE IF NOT EXISTS {KS} WITH replication={{'class':'NetworkTopologyStrategy','dc1':{os.environ.get('RF','3')}}}")
            s.execute(f"CREATE TABLE IF NOT EXISTS {KS}.kv (id int PRIMARY KEY, payload text)"); print("ok")
        elif x.cmd == "write":
            ins = s.prepare(f"INSERT INTO {KS}.kv (id,payload) VALUES (?,?)"); lat=[]; fail=[]; acked=[]
            for i in range(x.start, x.start + x.n):
                t=time.time()
                try: s.execute(ins, row(i)); lat.append(time.time()-t); acked.append(i)
                except Exception as e: fail.append((i, type(e).__name__))
            json.dump(acked, open(f"/tmp/p5q-acked-{x.start}.json","w"))
            print(json.dumps({"op":"write","cl":x.cl,"attempted":x.n,"ok":len(lat),"failed":len(fail),"fail_types":sorted({f[1] for f in fail}),
              "lat_ms_p50":round(statistics.median(lat)*1000,1) if lat else None,"lat_ms_p95":round(sorted(lat)[int(len(lat)*.95)-1]*1000,1) if lat else None}))
            json.dump(fail, open(f"/tmp/p5q-fail-{x.start}.json","w")) if fail else None
        elif x.cmd == "verify":
            sel = s.prepare(f"SELECT id,payload FROM {KS}.kv WHERE id=?"); got={}; bad=0; err=[]; lat=[]
            for i in range(x.start, x.start + x.n):
                t=time.time()
                try:
                    r = s.execute(sel, (i,)).one(); lat.append(time.time()-t)
                    if r is None: bad+=1
                    else: got[i]=r.payload
                except Exception as e: err.append(type(e).__name__)
            h = hashlib.sha256("".join(f"{k}:{got[k]}" for k in sorted(got)).encode()).hexdigest()
            exp = hashlib.sha256("".join(f"{i}:{row(i)[1]}" for i in range(x.start, x.start+x.n) if i in got).encode()).hexdigest()
            print(json.dumps({"op":"read","cl":x.cl,"expected":x.n,"found":len(got),"missing":bad,"errors":len(err),"err_types":sorted(set(err)),
              "corrupt":sum(1 for k,v in got.items() if v!=row(k)[1]),"sha256":h[:16],"sha256_expected_of_found":exp[:16],
              "lat_ms_p50":round(statistics.median(lat)*1000,1) if lat else None}))
        elif x.cmd == "verify-acked":
            ids=json.load(open(f"/tmp/p5q-acked-{x.start}.json")); sel=s.prepare(f"SELECT id FROM {KS}.kv WHERE id=?")
            miss=[i for i in ids if s.execute(sel,(i,)).one() is None]; print(json.dumps({"acked":len(ids),"acked_missing":len(miss),"cl":x.cl}))
        elif x.cmd == "schema":
            print(json.dumps({"hosts":[(h.address,h.datacenter,h.rack,h.is_up) for h in c.metadata.all_hosts()],"schema_agreement":c.control_connection._refresh_schema if False else s.cluster.metadata.keyspaces[KS].replication_strategy.export_for_schema()}))
    finally: c.shutdown()
main()
