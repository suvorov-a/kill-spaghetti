---
type: llm
focus: trace
weight: 3
---

plan.json has exactly two entries in copies, both marked as argument copies ("param" with scope ApplyBoost and name bEnabled, var bEnabled, "of" the function entry's NodeGuid): one whose only target is Control Booster.Active, and one whose targets are Finish Effect.Active and Finish Effect.Notify together - so one getter per call, not one per pin and not one shared by both calls
