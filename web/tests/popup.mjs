import { expect } from '@playwright/test'

export const popupMotionSelector = ['appear', 'enter', 'leave'].flatMap((phase) => [
  `.ant-zoom-${phase}`,
  `.ant-slide-up-${phase}`,
  ...['left', 'right', 'top', 'bottom'].map((side) => `.ant-drawer-panel-motion-${side}-${phase}`),
]).join(', ')

/** @param {import('@playwright/test').Locator} popup */
export async function waitForPopup(popup) {
  await expect(popup).toBeVisible()
  // Modal and Select put motion classes on the popup. Drawer puts them on its wrapper.
  const moving = `:is(${popupMotionSelector})`
  const settled = popup.page().locator(`:not(${moving}, ${moving} *)`)
  await expect(popup.and(settled), 'popup is visible and its motion has ended').toBeVisible()
}
