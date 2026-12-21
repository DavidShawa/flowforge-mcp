# AGENTS.md

`scripts/check` runs every check at once. The tests enforce the layers, the stored formats and the language of each file, and their messages say what to do. What follows is what no check can see.

- **All data is fictional.** No real company, person, code or data may appear anywhere: seed data, examples, tests, documents or commit messages. The demo company is "Brightwater Instruments".
- **`flowforge.db` in the repository root is the owner's demo database.** Do not write to it. For a manual run, copy it and set `FLOWFORGE_DB` to the copy. `flowforge reset` deletes every process and request in the file it is pointed at.
- **Do not adapt the server to one MCP client.** It works through the protocol only. What a client should do next goes into the tool result or the error message.
- **Text that an agent reads is part of the product.** Tool descriptions, field names and error messages decide how a model behaves, and an `error.message` says what to do next. A unit test cannot tell whether a model misreads a name: `not_provided: ["reason"]` once made one report a missing rejection reason, when it meant an optional form field left empty. After a rewording, run a real agent session against a copy of the database.
