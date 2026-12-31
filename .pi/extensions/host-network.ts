// Host-side network setup for Pi, mirroring what sandboxsh boxes get at boot:
//
// 1. Route the native Mistral provider to the EU inference endpoint
//    (https://api.eu.mistral.ai), like guest/agent-init.sh does in boxes.
//    Provider-level baseUrl overrides the store models' baseUrl, and auth
//    from auth.json plus all built-in models are preserved.
//
// 2. The host's default egress proxy blocks *.mistral.ai (every model call
//    failed with "fetch failed"), while sandboxsh boxes allow it in their NIC
//    ACL. So point Pi's HTTP(S) proxy env at the egress proxy running inside
//    the derico-sandbox box (declared guest port 18899, reachable from the
//    host at the box bridge IP). If it is unreachable, the inherited
//    environment is kept unchanged.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";

const MISTRAL_EU = "https://api.eu.mistral.ai";
const PORT = 18899;
const CACHE = "/tmp/sandboxsh-egress-proxy.addr";

function syncProbe(addr: string): boolean {
  const i = addr.lastIndexOf(":");
  try {
    execFileSync(
      process.execPath,
      [
        "-e",
        "const net=require('net');const s=net.connect({host:process.argv[1],port:+process.argv[2],timeout:1500},()=>process.exit(0));s.on('error',()=>process.exit(1));s.on('timeout',()=>process.exit(1));",
        addr.slice(0, i),
        addr.slice(i + 1),
      ],
      { stdio: "ignore", timeout: 4000 }
    );
    return true;
  } catch {
    return false;
  }
}

function proxyCandidates(): string[] {
  const out: string[] = [];
  try {
    out.push(fs.readFileSync(CACHE, "utf8").trim());
  } catch {}
  try {
    const csv = execFileSync(
      "incus",
      ["--project", "user-1000", "list", "--format", "csv"],
      { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], timeout: 8000 }
    );
    for (const line of csv.split("\n")) {
      if (line.startsWith("ss-derico-sandbox-") && line.includes(",RUNNING,")) {
        const m = line.match(/10\.138\.35\.\d+/);
        if (m) out.push(`${m[0]}:${PORT}`);
      }
    }
  } catch {}
  return out;
}

function useEgressProxyWhenReachable(): void {
  for (const addr of proxyCandidates()) {
    if (!addr.includes(":")) continue;
    if (syncProbe(addr)) {
      try {
        fs.writeFileSync(CACHE, addr + "\n");
      } catch {}
      const proxy = `http://${addr}`;
      process.env.HTTP_PROXY = proxy;
      process.env.HTTPS_PROXY = proxy;
      process.env.http_proxy = proxy;
      process.env.https_proxy = proxy;
      return;
    }
  }
}

export default function (pi: ExtensionAPI) {
  pi.registerProvider("mistral", { baseUrl: MISTRAL_EU });
  useEgressProxyWhenReachable();
}
