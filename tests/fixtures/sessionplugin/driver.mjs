import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const plugin = (await import(pathToFileURL(process.argv[2]).href)).default;
if (plugin.id !== "gideon.session-fence") {
    throw new Error("Unexpected plugin id");
}
const directory = process.argv[3] === undefined ? undefined : JSON.parse(process.argv[3]);
let callback;
const ctx = {
    location: { directory },
    tool: {
        async hook(name, handler) {
            if (name !== "execute.before" || callback !== undefined) {
                throw new Error("Unexpected hook registration");
            }
            callback = handler;
        },
    },
};
await plugin.setup(ctx);
if (typeof callback !== "function") {
    throw new Error("execute.before did not register a callback");
}
// The plugin instance's load directory belongs to setup.
ctx.location.directory = "/fictitious-after-setup";
const event = JSON.parse(readFileSync(0, "utf8"));
let outcome = "allow";
let message = "";
try {
    await callback(event);
} catch (error) {
    if (!(error instanceof Error)) throw error;
    outcome = "throw";
    message = error.message;
}
console.log(JSON.stringify({ outcome, message, event }));
