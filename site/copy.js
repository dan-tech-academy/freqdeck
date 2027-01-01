const button = document.querySelector("[data-copy]");
const command = document.querySelector("#deploy-command");
const status = document.querySelector(".copy-status");

if (navigator.clipboard?.writeText) {
  button.hidden = false;
  button.addEventListener("click", async () => {
    status.textContent = "";
    try {
      await navigator.clipboard.writeText(command.textContent);
      status.textContent = "Command copied.";
    } catch {
      status.textContent = "Copy unavailable. Select the command and copy it manually.";
    }
  });
}
