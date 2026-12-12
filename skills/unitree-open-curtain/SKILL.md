---
name: r1d-open-curtain
description: "Open a sliding curtain to the requested extent. Use for open the curtain or 打开窗帘 on Unitree R1-D."
compatibility: Python 3.10+ on Linux. Physical operation requires a configured R1-D controller and calibrated camera and motion interfaces.
---

# Open the curtain

English | [中文](SKILL.zh.md)

Open a sliding curtain to the requested extent. The agent uses the current camera images to select targets, movements, and when to stop. The controller checks and executes each requested movement.

## Before motion

Confirm authorization for the task, clear the work area, and confirm the operator can stop the robot. Run `./r1d check` from the skill directory and require `robot_ready: true`. [Safety](safety.md)

## Operation

1. Run `./r1d observe` and inspect the relevant views. Identify the target and clearance for the next movement. Use `project` if a calibrated point is needed.
2. Choose one action and its arguments from the current evidence. Preview it using the current observation ID, then execute the accepted movement with the same arguments and its preview ID. [Task guide](references/task.md) · [Tool reference](references/tools.md)
3. Inspect a fresh observation after each movement or refusal. Adjust, continue, or stop based on the new evidence. Follow the stop procedure if motion or contact is unexpected.
4. Verify the outcome from the final observation. The curtain has the requested opening, the jaws are clear, and the robot has stopped moving. Report unverified outcomes when the evidence is insufficient.
