---
tags: [skill-creator]
max_turns: 20
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

Скопировал через Ctrl+C ноды из BP_Example — ивент ShowStatus и три вызова Print String подряд. У каждого слева стоит Self (подключён к WorldContextObject), у последнего ещё геттер StatusText (подключён к InString). Они стоят слишком близко к вызовам — пилюля Self почти лежит на пине. T3D в файле param_gap.t3d. Приведи в порядок и положи готовый T3D в tidy.t3d — я сам вставлю его в граф через Ctrl+V. Редактор не трогай.

Input files: param_gap.t3d
