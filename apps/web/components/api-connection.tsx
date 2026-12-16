"use client";

import { useEffect, useState } from "react";

import { api } from "@/lib/browser-api";

export function ApiConnection() {
  const [status, setStatus] = useState("Connecting…");

  useEffect(() => {
    const check = () =>
      api.GET("/v1/me").then(
        ({ data }) => setStatus(data ? `Connected as ${data.email}` : "Can't reach your account."),
        () => setStatus("Can't reach the API."),
      );
    check();
    window.addEventListener("focus", check);
    return () => window.removeEventListener("focus", check);
  }, []);

  return <p className="text-muted-foreground">{status}</p>;
}
