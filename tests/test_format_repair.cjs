"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {sourceRange, replaceFragment} = require("../app/static/format-repair.js");

test("repair splices one exact CRLF fragment and preserves BOM, unknown notes and trailing bytes", () => {
  const text = "\ufeffTopic: Home\r\nQ: Why?\r\nWrong: tag\r\n\r\nUnknown original note 🎧\r\nQ: Next?\r\nA: Fine.\r\n\r\n";
  const context = {start_line: 2, end_line: 3, text: "Q: Why?\r\nWrong: tag\r\n"};
  const replacement = "Q: Why?\r\nA: Because it is quiet.\r\n";
  const result = replaceFragment(text, text, context, replacement);
  assert.equal(result, text.replace(context.text, replacement));
  assert.ok(result.startsWith("\ufeffTopic: Home\r\n"));
  assert.ok(result.endsWith("Unknown original note 🎧\r\nQ: Next?\r\nA: Fine.\r\n\r\n"));
});

test("the final source line and contexts without a final delimiter are handled exactly", () => {
  const text = "Q: Why?\nA: Yes.\nUnknown";
  assert.deepEqual(sourceRange(text, 3, 3), {start: 16, end: 23});
  assert.equal(replaceFragment(text, text, {start_line: 3, end_line: 3, text: "Unknown"}, "A: New."), "Q: Why?\nA: Yes.\nA: New.");
  const middle = {start_line: 2, end_line: 2, text: "A: Yes."};
  assert.equal(replaceFragment(text, text, middle, "A: No."), "Q: Why?\nA: No.\nUnknown");
});

test("stale snapshots, mismatched fragments and invalid ranges cannot modify source", () => {
  const text = "Q: Why?\nA: Yes.\n";
  const context = {start_line: 2, end_line: 2, text: "A: Yes.\n"};
  assert.throws(() => replaceFragment(text, text + "new", context, "bad"), /已过期/);
  assert.throws(() => replaceFragment(text, text, {...context, text: "A: Different."}, "bad"), /不一致/);
  assert.throws(() => replaceFragment(text, text, {...context, end_line: 99}, "bad"), /行号已经失效/);
});

for (const newline of ["\n", "\r\n", "\r"]) {
  for (const contextHasDelimiter of [false, true]) {
    for (const pastedEnding of ["", "\n", "\r\n"]) {
      test(`whole-fragment paste preserves one ${JSON.stringify(newline)} boundary (context delimiter=${contextHasDelimiter}, pasted=${JSON.stringify(pastedEnding)})`, () => {
        const fragment = ["Q: Broken?", "A: One.", "A: Two."].join(newline);
        const suffix = ["Q: Last?", "A: Good."].join(newline);
        const prefix = "Topic: Home" + newline;
        const original = prefix + fragment + newline + suffix;
        const context = {start_line: 2, end_line: 4, text: fragment + (contextHasDelimiter ? newline : "")};
        const replacement = "Q: Broken?" + newline + "A: One. Two.";
        assert.equal(replaceFragment(original, original, context, replacement + pastedEnding), prefix + replacement + newline + suffix);
      });
    }
  }
  for (const originalEnding of ["", newline]) {
    for (const contextHasDelimiter of [false, true]) {
      if (!originalEnding && contextHasDelimiter) continue;
      test(`EOF paste remains literal (${JSON.stringify(newline)}, source ending=${!!originalEnding}, context delimiter=${contextHasDelimiter})`, () => {
        const fragment = "Q: Broken?" + newline + "A: Old.";
        const original = "Topic: Home" + newline + fragment + originalEnding;
        const context = {start_line: 2, end_line: 3, text: fragment + (contextHasDelimiter ? originalEnding : "")};
        const replacement = "Q: Fixed?" + newline + "A: New.";
        assert.equal(replaceFragment(original, original, context, replacement), "Topic: Home" + newline + replacement);
        assert.equal(replaceFragment(original, original, context, replacement + newline), "Topic: Home" + newline + replacement + newline);
      });
    }
  }
}

test("existing blank separator lines outside the context are preserved without adding another", () => {
  const original = "Q: Broken?\nWrong tag\n\nQ: Last?\nA: Good.\n";
  const context = {start_line: 1, end_line: 2, text: "Q: Broken?\nWrong tag\n"};
  for (const ending of ["", "\n"]) {
    assert.equal(replaceFragment(original, original, context, "Q: Fixed?\nA: Good." + ending), "Q: Fixed?\nA: Good.\n\nQ: Last?\nA: Good.\n");
  }
});

test("deleting a complete bad region does not introduce a blank line", () => {
  const original = "Topic: Home\nWrong tag\nQ: Last?\nA: Good.";
  const context = {start_line: 2, end_line: 2, text: "Wrong tag\n"};
  assert.equal(replaceFragment(original, original, context, ""), "Topic: Home\nQ: Last?\nA: Good.");
});
