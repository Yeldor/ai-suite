/* background.js: opens the panel (toolbar button, right-click, keyboard). The work happens in the
 * panel, so nothing runs here once it is open, and nothing at all runs when it is closed. */
chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: 'ask', title: 'Ask AI Suite about “%s”', contexts: ['selection'] });
    chrome.contextMenus.create({ id: 'pick', title: 'Point AI Suite at something here', contexts: ['page', 'link', 'image', 'editable'] });
  });
});

function hand(tab, what) {
  // open() must come first and at once: the browser only allows it right after the person's click.
  chrome.sidePanel.open({ windowId: tab.windowId }).catch(() => {});
  chrome.storage.session.set({ pending: { ...what, tabId: tab.id, windowId: tab.windowId, at: Date.now() } })
    .then(() => chrome.runtime.sendMessage({ to: 'panel', kind: 'pending' })).catch(() => {});
}
chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (!tab) return;
  if (info.menuItemId === 'ask') hand(tab, { kind: 'ask', text: String(info.selectionText || '').slice(0, 6000) });
  if (info.menuItemId === 'pick') hand(tab, { kind: 'pick' });
});
chrome.commands.onCommand.addListener((name, tab) => { if (name === 'pick' && tab) hand(tab, { kind: 'pick' }); });
