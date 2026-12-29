// Resolve these before changing HOME for an isolated build.
import { homedir } from "node:os";
import { join } from "node:path";

const cacheHome = process.env.XDG_CACHE_HOME || join(homedir(), ".cache");
const cache = process.env.BLOOD_CACHE_DIR || join(cacheHome, "blood");
export const frozenPackages = {
  BLOOD_PKG_CACHE: process.env.BLOOD_PKG_CACHE || join(cache, "v1/pkgs"),
  BLOOD_PKG_OFFICIAL_REPO: process.env.BLOOD_PKG_OFFICIAL_REPO || "",
};
