import { loadState, startConnect, type ConnectionState } from "../../lib/connection";

const status = document.querySelector<HTMLParagraphElement>("#status")!;
const connect = document.querySelector<HTMLButtonElement>("#connect")!;

function describe(state: ConnectionState): string {
  if (state.status === "disconnected") return "This browser isn't connected to Stakeout.";
  const who = state.email ? `Connected as ${state.email}` : "Connected";
  return state.status === "connected" ? who : `${who}. Can't reach Stakeout right now.`;
}

connect.addEventListener("click", () => void startConnect());

void loadState().then((state) => {
  status.textContent = describe(state);
  connect.hidden = state.status !== "disconnected";
});
