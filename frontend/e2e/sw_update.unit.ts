import test from "node:test";
import assert from "node:assert/strict";
import { attachSwUpdateListeners } from "../src/lib/offlineStore.ts";

class MockEventTarget {
  private listeners = new Map<string, Array<() => void>>();

  addEventListener(type: string, cb: () => void) {
    const list = this.listeners.get(type) ?? [];
    list.push(cb);
    this.listeners.set(type, list);
  }

  emit(type: string) {
    for (const cb of this.listeners.get(type) ?? []) {
      cb();
    }
  }
}

test("dispatches mil:sw-updated when updatefound transitions to installed with active controller", () => {
  const reg = new MockEventTarget() as unknown as ServiceWorkerRegistration & MockEventTarget;
  const worker = new MockEventTarget() as unknown as { state: string } & MockEventTarget;
  worker.state = "installing";
  Object.defineProperty(reg, "installing", { value: worker, configurable: true });

  const dispatched: string[] = [];
  const mockWin = {
    dispatchEvent(ev: Event) {
      dispatched.push(ev.type);
      return true;
    },
  };

  attachSwUpdateListeners(reg, { controller: {} as ServiceWorker }, mockWin);
  reg.emit("updatefound");
  assert.deepEqual(dispatched, []);

  worker.state = "activating";
  worker.emit("statechange");
  assert.deepEqual(dispatched, []);

  worker.state = "installed";
  worker.emit("statechange");
  assert.deepEqual(dispatched, ["mil:sw-updated"]);
});

test("does not dispatch mil:sw-updated on first install when controller is null", () => {
  const reg = new MockEventTarget() as unknown as ServiceWorkerRegistration & MockEventTarget;
  const worker = new MockEventTarget() as unknown as { state: string } & MockEventTarget;
  worker.state = "installed";
  Object.defineProperty(reg, "installing", { value: worker, configurable: true });

  const dispatched: string[] = [];
  const mockWin = {
    dispatchEvent(ev: Event) {
      dispatched.push(ev.type);
      return true;
    },
  };

  attachSwUpdateListeners(reg, { controller: null }, mockWin);
  reg.emit("updatefound");
  worker.emit("statechange");
  assert.deepEqual(dispatched, []);
});
