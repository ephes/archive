for (const button of document.querySelectorAll("[data-copy-path]")) {
    button.addEventListener("click", async () => {
        const podcastUrl = new URL(button.dataset.copyPath, window.location.origin).href;
        const defaultLabel = button.dataset.defaultLabel || "Copy";
        const successLabel = button.dataset.successLabel || "Copied";

        try {
            await navigator.clipboard.writeText(podcastUrl);
            button.textContent = successLabel;
            window.setTimeout(() => {
                button.textContent = defaultLabel;
            }, 1500);
        } catch {
            window.prompt(`${defaultLabel}:`, podcastUrl);
        }
    });
}

// A double click must not save twice: the second answer would call the item a
// duplicate whose changes were not saved. Later submits (after a stopped or failed
// request) pass.
const REPEATED_SUBMIT_MS = 2000;

for (const form of document.querySelectorAll('form[method="post"]')) {
    let submittedAt = -Infinity;
    form.addEventListener("submit", (event) => {
        if (event.timeStamp - submittedAt < REPEATED_SUBMIT_MS) {
            event.preventDefault();
            return;
        }
        submittedAt = event.timeStamp;
    });
}
