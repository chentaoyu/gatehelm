import { theme, type ThemeConfig } from 'antd'

/**
 * 颜色规则：界面用中性色，只有一个强调色（蓝）。
 * 红 = 阻塞、高风险、失败；黄 = 等待验收、提醒；绿 = 完成、实测通过。其余状态不上色。
 */
const light = {
  bg: '#f6f7f9', panel: '#ffffff', raised: '#ffffff', column: '#eff1f4', line: '#e3e6eb', border: '#d3d7de',
  text: '#1b1f26', muted: '#5b6370', accent: '#2f5fd0', accentText: '#2a55bd', green: '#166c40', amber: '#946200', red: '#c4343a',
  greenBg: '#edf7f1', greenLine: '#bcdcca', amberBg: '#fdf7e6', amberLine: '#ecdcab', redBg: '#fdf1f1', redLine: '#f0cacc', accentBg: '#eff4fe', accentLine: '#c6d5f6',
}
const dark: typeof light = {
  bg: '#14161a', panel: '#1d2025', raised: '#25292f', column: '#181b1f', line: '#2c3037', border: '#3c424b',
  text: '#e4e7eb', muted: '#a0a7b2', accent: '#3f6fe0', accentText: '#8fb0ff', green: '#5cc48d', amber: '#dcae4e', red: '#f0868a',
  greenBg: '#1b2a23', greenLine: '#2f5a44', amberBg: '#2a261b', amberLine: '#574a26', redBg: '#2e2122', redLine: '#64383b', accentBg: '#1e2738', accentLine: '#35508c',
}

export function buildTheme(isDark: boolean): { config: ThemeConfig; vars: Record<string, string> } {
  const c = isDark ? dark : light
  const flat = { primaryShadow: 'none', defaultShadow: 'none', dangerShadow: 'none' }
  return {
    config: {
      algorithm: isDark ? theme.darkAlgorithm : theme.defaultAlgorithm,
      token: {
        colorPrimary: c.accent, colorInfo: c.accent, colorSuccess: c.green, colorWarning: c.amber, colorError: c.red,
        colorLink: c.accentText, colorLinkHover: c.accentText, colorBgLayout: c.bg, colorBgContainer: c.panel, colorBgElevated: c.raised,
        // 提示框底色直接指定，避免由深色推算出浑浊的颜色
        colorSuccessBg: c.greenBg, colorSuccessBorder: c.greenLine, colorWarningBg: c.amberBg, colorWarningBorder: c.amberLine,
        colorErrorBg: c.redBg, colorErrorBorder: c.redLine, colorInfoBg: c.accentBg, colorInfoBorder: c.accentLine, colorPrimaryBg: c.accentBg,
        colorBorder: c.border, colorBorderSecondary: c.line, colorText: c.text, colorTextSecondary: c.muted, colorTextDescription: c.muted, borderRadius: 8,
      },
      components: {
        Button: flat,
        Descriptions: { labelColor: c.muted },
        Menu: { horizontalItemSelectedColor: c.accentText, itemColor: c.muted },
        Segmented: { trackBg: c.column, itemSelectedBg: c.raised, itemColor: c.muted, itemSelectedColor: c.text },
        Table: { headerBg: c.panel, headerColor: c.muted, headerSplitColor: 'transparent' },
      },
    },
    vars: {
      '--bg': c.bg, '--panel': c.panel, '--column': c.column, '--line': c.line, '--text': c.text, '--muted': c.muted,
      '--accent': c.accentText, '--ok': c.green, '--warn': c.amber, '--bad': c.red,
    },
  }
}
