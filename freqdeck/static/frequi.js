const entry = JSON.parse(document.querySelector("#frequi-entry").dataset.entry);
const key = "ftAuthLoginInfo";
const botId = "freqdeck-local";
let bots;
try {
  bots = JSON.parse(localStorage.getItem(key));
} catch {
  bots = {};
}
localStorage.setItem(key, JSON.stringify({
  ...bots,
  [botId]: { ...entry, apiUrl: window.location.origin },
}));
localStorage.setItem("ftSelectedBot", botId);
window.location.replace("/");
