import type { Locator } from '@playwright/test'

export const popupMotionSelector: string
export function waitForPopup(popup: Locator): Promise<void>
