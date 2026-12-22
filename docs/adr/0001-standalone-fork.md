# Standalone plugin with adapted copies

We adapt skills from mattpocock-skills (MIT) and elephant-goldfish-model (Apache-2.0) into one self-contained plugin instead of layering on top of them. The point of this project is to change how those skills connect, and layering would tie us to upstream names and versioned install paths. The cost is that upstream improvements must be merged by hand, so each adapted skill records its source and version in `CREDITS.md`.
