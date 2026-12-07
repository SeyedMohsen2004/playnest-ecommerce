export type SingleFlightGuard = {
  tryStart: () => boolean;
  release: () => void;
};

export function createSingleFlightGuard(): SingleFlightGuard {
  let active = false;
  return {
    tryStart() {
      if (active) return false;
      active = true;
      return true;
    },
    release() {
      active = false;
    },
  };
}
