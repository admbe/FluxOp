import { Pin, PinOff } from "lucide-react";
import { useState } from "react";

import { isWatched, toggleWatch } from "../watch";

/** Pin/unpin toggle for the VM watchlist. Chunk-light: no chart imports. */
export function WatchPinButton({ vmId, name }: { vmId: string; name: string }) {
  const [watched, setWatched] = useState(() => isWatched(vmId));
  return (
    <button
      type="button"
      className="button button--ghost"
      aria-pressed={watched}
      title={watched ? "Remove from the VM watchlist" : "Pin to the VM watchlist"}
      onClick={() => {
        toggleWatch(vmId, name);
        setWatched(isWatched(vmId));
      }}
    >
      {watched ? <PinOff size={14} /> : <Pin size={14} />}
      {watched ? "Watching" : "Watch"}
    </button>
  );
}
