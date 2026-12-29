// 个人记忆两层注入（pi 扩展）— 跟其他宿主走同一份数据。
//
// 常驻层：personal-inject.py（reflect 归纳通用沟通原则，每日缓存），会话内只注入一次。
// 按需层：personal-recall.py（拿当前这句提问去 personal 库 recall，按相关度阈值过滤），每轮都查。
//
// 记忆服务不可用时静默跳过——不注入、不打断会话。
//
// 环境变量：
//   HINDSIGHT_PYTHON  python 解释器路径，默认 "python3"
//   HINDSIGHT_HOME    脚本所在目录，默认 ~/.hindsight

import { execFileSync } from "node:child_process";
import { homedir } from "node:os";
import { join } from "node:path";

const BASE = process.env.HINDSIGHT_HOME || join(homedir(), ".hindsight");
const INJECT = join(BASE, "personal-inject.py");
const RECALL = join(BASE, "personal-recall.py");
const PYTHON = process.env.HINDSIGHT_PYTHON || "python3";
const MARKER = "个人记忆 · Hindsight personal 库";

let residentDone = false;

function run(script, args, input, timeout) {
  try {
    const out = execFileSync(PYTHON, [script, ...args], {
      encoding: "utf-8",
      input,
      timeout,
    });
    return JSON.parse(out)?.hookSpecificOutput?.additionalContext ?? "";
  } catch {
    return "";
  }
}

export default (pi) => {
  pi.on("before_agent_start", async (event) => {
    const prompt = event.systemPrompt ?? "";
    const blocks = [];

    if (!residentDone) {
      const resident = run(INJECT, ["SessionStart", "--hook"], undefined, 60000);
      if (resident.trim()) {
        blocks.push(resident);
        residentDone = true;
      }
    }

    if (event.messageType === "user" && (event.prompt ?? "").trim().length >= 4) {
      const onDemand = run(
        RECALL,
        [],
        JSON.stringify({ prompt: event.prompt, hook_event_name: "UserPromptSubmit" }),
        20000,
      );
      if (onDemand.trim()) blocks.push(onDemand);
    }

    const block = blocks.filter(Boolean).join("\n\n");
    if (!block.trim()) return {};
    if (prompt.includes(MARKER)) return {};
    return { systemPrompt: prompt + "\n\n" + block };
  });
};
