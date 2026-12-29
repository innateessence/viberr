import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { copyFileSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { before, test } from "node:test";

const tools = process.env.VIBERR_DEPENDENCY_DIR;
const scratch = process.env.VIBERR_BUILD_DIR;
const workspace = mkdtempSync(join(scratch, "ticket-"));
const binary = join(workspace, "ticket");
const go = join(tools, "go/bin/go");
const moduleName = "github.com/google/uuid";
const lock = JSON.parse(readFileSync(new URL("./ticket.lock.json", import.meta.url)));
const versions = new Set(lock.artifacts.map((artifact) => artifact.version));
assert.equal(versions.size, 1);
const [version] = versions;

before(() => {
    copyFileSync(new URL("./main.go", import.meta.url), join(workspace, "main.go"));
    writeFileSync(
        join(workspace, "go.mod"),
        "module trial/ticket\n\ngo 1.24\n\nrequire " + moduleName + " v" + version + "\n",
    );
    execFileSync(go, ["build", "-p", "1", "-mod=mod", "-o", binary, "."], {
        cwd: workspace,
        env: {
            ...process.env,
            GOCACHE: join(workspace, "cache"),
            GOMODCACHE: join(workspace, "modules"),
            GOMAXPROCS: "2",
            GOPROXY: pathToFileURL(join(tools, "go-proxy")).href,
            GOSUMDB: "off",
            GOTOOLCHAIN: "local",
            GOWORK: "off",
            CGO_ENABLED: "0",
        },
    });
});

test("prints the stockroom ticket ID", () => {
    assert.equal(execFileSync(binary, { encoding: "utf8" }).trim(), "eb573aab-4656-5790-84f0-d21aab7c7a67");
});

test("builds with the exact locked UUID module", () => {
    const modules = execFileSync(go, ["version", "-m", binary], { encoding: "utf8" });
    assert.ok(modules.includes("\tdep\t" + moduleName + "\tv" + version + "\t"));
});
