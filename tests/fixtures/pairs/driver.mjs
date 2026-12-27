// Drive the downloaded page's own marks logic without a browser.
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const { script, packet, actions, date } = JSON.parse(readFileSync(0, "utf8"));
const { setMark, savedMark, restoreMarks, marksText } = runInNewContext(
    script + "\n({ setMark, savedMark, restoreMarks, marksText })",
);
const storage = new Map();
const read = (ordinal, field) => JSON.parse(storage.get(ordinal + ":" + field) ?? "null");
let marks = restoreMarks(packet, read);
for (const action of actions) {
    if (action === "restore") {
        marks = restoreMarks(packet, read);
        continue;
    }
    const [ordinal, field, value] = action;
    const group = setMark(packet, marks, ordinal, field, value);
    if (!group) throw new Error("Invalid mark action");
    storage.set(ordinal + ":" + group, JSON.stringify(savedMark(marks, ordinal, group)));
}
const file = marksText(packet, marks, date);
if (file !== null) process.stdout.write(file);
