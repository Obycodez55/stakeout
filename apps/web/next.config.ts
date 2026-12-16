import type { NextConfig } from "next";

const config: NextConfig = {
  // Stops `next dev` writing AGENTS.md and other assistant instruction files into the repo.
  agentRules: false,
  experimental: { agentUpgrade: false },
};

export default config;
