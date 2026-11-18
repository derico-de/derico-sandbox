import assert from "node:assert/strict";
import { once } from "node:events";
import { join } from "node:path";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { pathToFileURL } from "node:url";

const relayUrl = process.env.SANDBOXSH_TEST_RELAY;
const packageDir = process.env.SANDBOXSH_TEST_REMOTE_PI_PACKAGE
    ?? "/home/dev/.pi/agent/npm/node_modules/remote-pi";

test("sandbox relay authenticates, stays live, and accepts reconnection", {
    skip: !relayUrl,
    timeout: 120_000,
}, async (t) => {
    const { RelayClient } = await import(pathToFileURL(join(packageDir, "dist/transport/relay_client.js")));
    const { generateEd25519Keypair } = await import(pathToFileURL(join(packageDir, "dist/pairing/crypto.js")));
    const client = new RelayClient(relayUrl.replace(/^http/, "ws"), generateEd25519Keypair());
    t.after(() => client.close());
    const connect = async () => {
        let timer;
        try {
            await Promise.race([
                client.connect({ roomId: "sbsh-gw-test" }),
                new Promise((_, reject) => {
                    timer = setTimeout(() => reject(new Error("relay connection timed out")), 5000);
                }),
            ]);
        } finally {
            clearTimeout(timer);
        }
    };
    await connect();
    assert.ok(client.isOpen(), "initial authenticated connection failed");
    await delay(Number(process.env.SANDBOXSH_TEST_RELAY_IDLE_MS ?? 1000));
    assert.ok(client.isOpen(), "relay connection dropped while idle");
    const closed = once(client, "close");
    client.close();
    await closed;
    await connect();
    assert.ok(client.isOpen(), "reconnection failed");
});
