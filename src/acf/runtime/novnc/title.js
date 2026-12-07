// Capture the installed title before noVNC's modules start. Keep it across
// remote desktop-name changes, disconnects, and reconnects.
(() => {
    const element = document.querySelector('title');
    const title = element.textContent;
    new MutationObserver(() => {
        if (element.textContent !== title) element.textContent = title;
    }).observe(element, {childList: true, characterData: true, subtree: true});
})();
