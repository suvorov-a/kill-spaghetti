# kill-spaghetti

**Содержание / Contents:** [Русский](#русский) · [English](#english)

---

## Русский

Скилл для [Claude Code](https://claude.com/claude-code): раскладывает ноды Blueprint в Unreal Engine слева направо,
ставит параметры (геттеры, `Self`) рядом с нодами, которые они питают, — не ближе 32 px, чтобы провод был виден.
Общий `Self` получает копию у каждого вызова, а аргумент функции — локальный геттер у далёкого потребителя вместо
длинного провода от входа функции. Убирает наложения, ведёт длинные провода через reroute (лишние reroute на
коротких проводах убирает) и обводит цепочку комментарием. **Логику не меняет и ничего не удаляет**, кроме лишних
reroute на коротких проводах.

**До**

![До](docs/images/before.png)

**После**

![После](docs/images/after.png)

### Установка

В папке проекта Unreal (рядом с `.uproject`):

```powershell
git clone https://github.com/suvorov-a/kill-spaghetti .claude/skills/kill-spaghetti
```

Нужны Python 3.8+ и Unreal Editor с MCP-сервером VibeUE. В новой сессии Claude Code напишите: «причеши блюпринт».

### Важно

Раскладка меняет `.uasset`. Перед применением скилл делает бэкап; откат — `STAGE="restore"` (Ctrl+Z не откатит).
Правила и все команды — в [SKILL.md](SKILL.md).

[MIT](LICENSE). Unreal Engine — торговая марка Epic Games, проект с ней не связан.

---

## English

A [Claude Code](https://claude.com/claude-code) skill that tidies Unreal Engine Blueprint graphs: execution runs
left to right, parameters (getters, `Self`) sit next to the nodes they feed — at least 32 px away, so the wire stays
visible. A shared `Self` gets its own copy at every call, and a function argument gets a local getter next to a far
consumer instead of a long wire from the function entry. Nothing overlaps, long wires go through reroutes (needless
reroutes on short wires are dropped), and the chain is wrapped in a comment. **The logic stays the same; nothing is
deleted** except needless reroutes on short wires.

**Before**

![Before](docs/images/before.png)

**After**

![After](docs/images/after.png)

### Install

In your Unreal project folder (next to the `.uproject`):

```powershell
git clone https://github.com/suvorov-a/kill-spaghetti .claude/skills/kill-spaghetti
```

Requires Python 3.8+ and Unreal Editor with the VibeUE MCP server. In a new Claude Code session, say: "tidy up this blueprint".

### Heads-up

Tidying changes the `.uasset`. The skill makes a backup before applying; to undo, use `STAGE="restore"` (Ctrl+Z will not).
Rules and all commands: [SKILL.md](SKILL.md) (in Russian).

[MIT](LICENSE). Unreal Engine is a trademark of Epic Games; this project is not affiliated with it.
