const entry = JSON.parse(document.querySelector("#frequi-entry").dataset.entry);
const key = "ftAuthLoginInfo";
const apiUrl = window.location.origin;
let bots;
try {
  bots = JSON.parse(localStorage.getItem(key));
} catch {
  bots = {};
}
bots ??= {};
let botId = Object.keys(bots).find((id) => bots[id]?.apiUrl === apiUrl);
if (!botId) {
  botId = "freqdeck-local";
  for (let suffix = 2; Object.hasOwn(bots, botId); suffix++) {
    botId = `freqdeck-local-${suffix}`;
  }
}
localStorage.setItem(key, JSON.stringify({
  ...bots,
  [botId]: { ...bots[botId], ...entry, apiUrl },
}));
localStorage.setItem("ftSelectedBot", botId);
window.location.replace("/");
