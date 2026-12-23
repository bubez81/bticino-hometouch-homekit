'use strict';
// A HomeKit lightbulb inside the video doorbell accessory that switches the
// entrance panel's staircase light (OpenWebNet *8*23). The panel runs the light
// on its own timer and gives no state back, so the tile is momentary: a press
// sends the command and shows "on" briefly, then returns to "off". Turning the
// tile off sends nothing; there is only one command to give.
const {request} = require('./ipc');

const ON_SECONDS = 3;
// The listener waits up to 20 s for a reconnection and 3 s for the HOMETOUCH's answer.
const OPEN_TIMEOUT_SECONDS = 30;

function addStaircaseLight(api, accessory, light, socket, log, {ipc = request, setTimer = setTimeout} = {}) {
  const {Service, Characteristic} = api.hap;
  const id = 'staircase_light';
  const name = String(light?.name || 'Luce scale').slice(0, 64) || 'Luce scale';
  const service = accessory.getServiceById?.(Service.Lightbulb, id)
    || accessory.addService(Service.Lightbulb, name, id);
  service.setCharacteristic(Characteristic.Name, name);
  if (Characteristic.ConfiguredName) {
    if (!service.testCharacteristic(Characteristic.ConfiguredName)) service.addOptionalCharacteristic(Characteristic.ConfiguredName);
    service.setCharacteristic(Characteristic.ConfiguredName, name);
  }
  let on = false, pending = false, timer = null;
  service.getCharacteristic(Characteristic.On).onGet(() => on).onSet(async value => {
    // Only a press (on) acts; turning the momentary tile off sends nothing.
    if (value !== true) { on = false; if (timer) { clearTimeout(timer); timer = null; } return; }
    if (pending) return;
    pending = true;
    let result;
    try { result = await ipc(socket, 'staircase_light', {}, OPEN_TIMEOUT_SECONDS * 1000); }
    catch (error) { result = {ok: false, error: error.message}; }
    pending = false;
    if (result?.ok) {
      log.info(`Luce scale: ${result.state === 'confirmed' ? 'confermata dal HOMETOUCH' : 'inviata'}`);
      on = true;
      service.updateCharacteristic(Characteristic.On, true);
      if (timer) clearTimeout(timer);
      timer = setTimer(() => { timer = null; on = false; service.updateCharacteristic(Characteristic.On, false); }, ON_SECONDS * 1000);
    } else {
      log.warn(`Luce scale: non riuscita (${result?.error || 'errore'})`);
      on = false;
      service.updateCharacteristic(Characteristic.On, false);
    }
  });
  service.updateCharacteristic(Characteristic.On, false);
  return service;
}

module.exports = {addStaircaseLight, ON_SECONDS, OPEN_TIMEOUT_SECONDS};
