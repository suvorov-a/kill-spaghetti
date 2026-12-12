# kill-spaghetti

**Содержание / Contents:** [Русский](#русский) · [English](#english)

---

## Русский

Скилл для [Claude Code](https://claude.com/claude-code): раскладывает ноды Blueprint в Unreal Engine слева направо,
ставит геттеры вплотную к нодам, которые они питают, убирает наложения, ведёт длинные провода через reroute и
обводит цепочку комментарием. **Ничего не удаляет.**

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
left to right, getters sit right next to the nodes they feed, nothing overlaps, long wires go through reroutes,
and the chain is wrapped in a comment. **Nothing is deleted.**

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
