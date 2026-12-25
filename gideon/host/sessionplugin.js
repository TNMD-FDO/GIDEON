import { spawn } from "node:child_process";

const ADAPTER_PROGRAM = "/usr/local/sbin/gideon-session-adapter";
// exempt: a harness bound on one local process, in milliseconds.
const PLUGIN_TIMEOUT_MS = 10000;
const REFUSAL = "gideon-session-plugin (unreadable): The session plugin could not run or read the session adapter, so this call is refused. Answer it as it stands, never re-spelled.";

function runAdapter(message) {
    return new Promise((resolve, reject) => {
        let child;
        try {
            child = spawn(ADAPTER_PROGRAM, ["opencode"], {
                stdio: ["pipe", "pipe", "pipe"],
                env: {},
                timeout: PLUGIN_TIMEOUT_MS,
                killSignal: "SIGKILL",
            });
        } catch {
            reject(new Error(REFUSAL));
            return;
        }

        let failed = false;
        let stdout = "";
        let stderr = "";
        const markError = () => { failed = true; };
        child.on("error", markError);
        child.stdin.on("error", markError);
        child.stdout.on("error", markError);
        child.stderr.on("error", markError);
        child.stdout.setEncoding("utf8").on("data", (chunk) => { stdout += chunk; });
        child.stderr.setEncoding("utf8").on("data", (chunk) => { stderr += chunk; });

        // Close arrives after both output streams finish, so even a late diagnostic blocks.
        child.on("close", (code, signal) => {
            if (!failed && code === 0 && signal === null && !stdout && !stderr) {
                resolve();
                return;
            }
            // Only the adapter's refusal, exit 2 with a line, is passed on; any other outcome is the fixed text.
            const reason = !failed && signal === null && code === 2
                ? stderr.split(/[\r\n]+/).map((line) => line.trim()).find(Boolean)
                : undefined;
            reject(new Error(reason || REFUSAL));
        });
        try {
            child.stdin.end(message);
        } catch {
            markError();
        }
    });
}

export default {
    id: "gideon.session-fence",
    async setup(ctx) {
        // The event carries no working directory, so calls are judged against the load directory;
        // the adapter refuses OpenCode's directory change, so a session cannot leave it.
        const directory = ctx.location?.directory;
        await ctx.tool.hook("execute.before", async (event) => {
            let message;
            try {
                message = JSON.stringify({
                    tool: event.tool, input: event.input, sessionID: event.sessionID, directory,
                });
            } catch {
                throw new Error(REFUSAL);
            }
            await runAdapter(message);
        });
    },
};
