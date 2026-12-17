---
type: llm
focus: trace
weight: 1
---

The logic is unchanged: RunTwice -> Print String 1 -> Print String 2 -> Print String 3 (exec), and every Print String still gets a Self value in WorldContextObject (the original Self feeds the first call, the new copies feed the others)
