---
type: llm
focus: trace
weight: 1
---

The logic is unchanged: RunTwice -> "start" -> "one" -> "two" (exec), the loop wire "two".then -> "start".execute is still there, and each of "one" and "two" still gets its own Self in WorldContextObject
