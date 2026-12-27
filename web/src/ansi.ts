// 去掉 ANSI 转义序列：CSI（颜色、光标控制等）与 OSC（如终端超链接，保留链接文字）
const ANSI = /\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])/g

export function stripAnsi(text: string): string {
  return text.includes('\x1b') ? text.replace(ANSI, '') : text
}
