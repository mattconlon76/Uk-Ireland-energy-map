// Gas Transmission layer: renders static GeoJSON pipelines and asset markers.
// Operational data is read from data/gas/operational/latest.json, which scripts/update_gas_operational.py writes.

function initGasTransmission(map, layer) {
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  // Approximate screen bearing (degrees) between two [lon, lat] points, used to rotate direction arrows
  function bearing(from, to) {
    const dx = (to[0] - from[0]) * Math.cos(((from[1] + to[1]) / 2) * Math.PI / 180);
    const dy = to[1] - from[1];
    return Math.atan2(dx, dy) * 180 / Math.PI;
  }

  // Flattens the operational JSON for one asset. Returns null if there is no record, so the tooltip shows "No data".
  let operationalAssets = {};
  let operationalSource = null;
  let operationalTimestamp = null;
  function getOperationalData(assetId) {
    const rec = operationalAssets[assetId];
    if (!rec) return null;
    const flow = rec.flow || null;
    const cv = rec.calorific_value || null;
    const pressure = rec.pressure || null;
    const first = flow || cv || pressure;
    return {
      flow: flow ? flow.value : null,
      flow_unit: flow ? flow.unit : '',
      pressure: pressure ? pressure.value : null,
      pressure_unit: pressure ? pressure.unit : 'bar',
      calorific_value: cv ? cv.value : null,
      cv_unit: cv ? cv.unit : 'MJ/m³',
      timestamp: first ? `Gas day ${first.gas_day}, published ${first.published_at}` : operationalTimestamp,
      source: operationalSource
    };
  }

  function pipelinePopup(p) {
    const status = p.geometry_status === 'verified'
      ? 'Verified geometry (source dataset)'
      : '<b>INDICATIVE geometry</b>, not a surveyed pipeline alignment';
    return `
      <strong>${esc(p.name)}</strong><br><br>
      ${status}<br>
      ${esc(p.note)}<br><br>
      <small>Source: ${esc(p.source)}</small>
    `;
  }

  function compressorPopup(a) {
    return `
      <strong>${esc(a.name)}</strong><br><br>
      <b>Operator:</b> ${esc(a.operator)}<br>
      <b>Geographic location:</b> ${a.lat.toFixed(4)}, ${a.lon.toFixed(4)} (${esc(a.location_status)}). ${esc(a.location_note)}<br>
      <b>Infrastructure function:</b> ${esc(a.function)}<br>
      <b>Existing drive technology:</b> ${esc(a.drive_technology)}<br>
      <b>Electrification project:</b> ${esc(a.electrification)}<br>
      <b>Project status:</b> ${esc(a.project_status)}<br>
      <b>Expected completion:</b> ${esc(a.expected_completion)}<br><br>
      <small>Source: <a href="${esc(a.source)}" target="_blank" rel="noopener">Gas Networks Ireland</a></small>
    `;
  }

  function entryExitPopup(a) {
    return `
      <strong>${esc(a.name)}</strong><br><br>
      <b>Operator:</b> ${esc(a.operator)}<br>
      <b>Geographic location:</b> ${a.lat.toFixed(4)}, ${a.lon.toFixed(4)} (${esc(a.location_status)}). ${esc(a.location_note)}<br>
      <b>Function:</b> ${esc(a.function)}<br><br>
      <small>Source: ${esc(a.source)}</small>
    `;
  }

  // Hover summary for nodes. Shows "No data" for any value not yet supplied by getOperationalData.
  function hoverTooltip(a) {
    const op = getOperationalData(a.id) || {};
    const val = (v, unit) => (v === null || v === undefined || v === '') ? 'No data' : `${esc(v)} ${esc(unit)}`;
    return `
      <strong>${esc(a.name)}</strong><br>
      Flow: ${val(op.flow, op.flow_unit)}<br>
      Pressure: ${val(op.pressure, op.pressure_unit)}<br>
      Calorific value: ${val(op.calorific_value, op.cv_unit)}<br>
      <small>Timestamp: ${op.timestamp ? esc(op.timestamp) : 'No data'}<br>
      Source: ${op.source ? esc(op.source) : 'No live data connected'}</small>
    `;
  }

  Promise.all([
    fetch('./data/gas/transmission_pipelines.geojson').then(r => {
      if (!r.ok) throw new Error('Pipeline data unavailable');
      return r.json();
    }),
    fetch('./data/gas/transmission_assets.json').then(r => {
      if (!r.ok) throw new Error('Asset data unavailable');
      return r.json();
    }),
    // Operational data is optional; if it fails to load, tooltips keep showing "No data".
    fetch('./data/gas/operational/latest.json').then(r => r.ok ? r.json() : null).catch(() => null)
  ])
  .then(([pipelines, assets, operational]) => {
    if (operational) {
      operationalAssets = operational.assets || {};
      operationalSource = operational.source || null;
      operationalTimestamp = operational.generated_at ? `Fetched ${operational.generated_at}` : null;
    }

    pipelines.features.forEach(f => {
      const p = f.properties;
      const coords = f.geometry.coordinates.map(([lon, lat]) => [lat, lon]);
      const indicative = p.geometry_status !== 'verified';

      L.polyline(coords, {
        color: '#1f6fd1',
        weight: 3,
        opacity: 0.85,
        dashArray: indicative ? '6 6' : null
      })
        .bindPopup(pipelinePopup(p))
        .addTo(layer);

      // Direction arrow at the midpoint, showing the normal direction of gas transport (not measured flow)
      const lonlat = f.geometry.coordinates;
      const mid = Math.floor(lonlat.length / 2);
      const a = lonlat[mid - 1] || lonlat[0];
      const b = lonlat[mid];
      const from = p.flow_reverse_coords ? b : a;
      const to = p.flow_reverse_coords ? a : b;
      const deg = bearing(from, to);
      const midLatLng = [lonlat[mid][1], lonlat[mid][0]];

      L.marker(midLatLng, {
        icon: L.divIcon({
          className: 'gas-direction-arrow',
          html: `<div style="transform:rotate(${deg}deg);color:#1f6fd1;font-size:12px;line-height:14px;text-align:center">&#9650;</div>`,
          iconSize: [14, 14],
          iconAnchor: [7, 7]
        }),
        interactive: false,
        keyboard: false
      }).addTo(layer);
    });

    assets.forEach(a => {
      const isCompressor = a.kind === 'compressor';
      const marker = isCompressor
        ? L.marker([a.lat, a.lon], {
            icon: L.divIcon({
              className: 'gas-compressor-icon',
              html: '<div style="width:12px;height:12px;background:#1f6fd1;border:2px solid #fff;box-shadow:0 0 2px #333"></div>',
              iconSize: [16, 16],
              iconAnchor: [8, 8]
            })
          })
        : L.circleMarker([a.lat, a.lon], {
            radius: 6,
            color: '#0b3d91',
            fillColor: '#ffffff',
            fillOpacity: 1,
            weight: 3
          });

      marker.bindPopup(isCompressor ? compressorPopup(a) : entryExitPopup(a));
      marker.bindTooltip(() => hoverTooltip(a), { sticky: true });
      marker.addTo(layer);
    });

  })
  .catch(error => {
    console.error('Gas transmission data loading error:', error);
  });

  return { getOperationalData };
}
