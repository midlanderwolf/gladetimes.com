import React, {
  type ReactElement,
  memo,
  useEffect,
  useState,
} from "react";
import { type MapLayerMouseEvent, Marker } from "react-map-gl/maplibre";

// a vehicle's marker fades out steadily between these two ages (in minutes)
// - full opacity up to STALE_FADE_START, then linearly down to
// STALE_FADE_MIN_OPACITY (85% transparent) at STALE_FADE_END (by which
// point it's also been dropped from the map entirely - see
// import_live_vehicles.py's `expiry`)
const STALE_FADE_START_MINUTES = 15;
const STALE_FADE_END_MINUTES = 60;
const STALE_FADE_MIN_OPACITY = 0.15;
// how often to recheck staleness for markers whose data hasn't changed -
// matches the "a bit more transparent each minute" granularity
const STALENESS_CHECK_INTERVAL = 60000;

export function getStaleOpacity(datetime: string): number {
  const ageMinutes = (Date.now() - Date.parse(datetime)) / 60000;
  if (ageMinutes <= STALE_FADE_START_MINUTES) {
    return 1;
  }
  if (ageMinutes >= STALE_FADE_END_MINUTES) {
    return STALE_FADE_MIN_OPACITY;
  }
  return (
    1 -
    ((ageMinutes - STALE_FADE_START_MINUTES) /
      (STALE_FADE_END_MINUTES - STALE_FADE_START_MINUTES)) *
      (1 - STALE_FADE_MIN_OPACITY)
  );
}

export function getClickedVehicleMarkerId(
  e: MapLayerMouseEvent,
): number | undefined {
  // handle click on VehicleMarker element
  // react-map-gl also fires mouseenter on mouseout from the canvas, where the marker is the relatedTarget
  const target =
    e.originalEvent.type === "mouseout"
      ? e.originalEvent.relatedTarget
      : e.originalEvent.target;
  if (target instanceof HTMLElement || target instanceof SVGElement) {
    let vehicleId = target.dataset.vehicleId;
    if (!vehicleId && target.parentElement) {
      vehicleId = target.parentElement.dataset.vehicleId;
    }
    if (
      !vehicleId &&
      (target.firstChild instanceof HTMLElement ||
        target.firstChild instanceof SVGElement)
    ) {
      vehicleId = target.firstChild.dataset.vehicleId;
    }
    if (vehicleId) {
      return Number.parseInt(vehicleId, 10);
    }
  }
}

export type Vehicle = {
  id: number;
  journey_id?: number;
  coordinates: [number, number];
  heading?: number;
  datetime: string;
  destination: string;
  block?: string;
  trip_id?: number;
  service_id?: number;
  service?: {
    url?: string;
    line_name: string;
  };
  vehicle?: {
    url: string;
    name: string;
    features?: string;
    livery?: number;
    colour?: string;
    text_colour?: string;
    css?: string;
    right_css?: string;
  };
  progress?: {
    id: number;
    sequence: number;
    prev_stop: string;
    next_stop: string;
    progress: number;
  };
  delay?: number;
  seats?: string;
  wheelchair?: string;
};

type VehicleMarkerProps = {
  vehicle: Vehicle;
  selected: boolean;
};

function VehicleMarker({ vehicle, selected }: VehicleMarkerProps) {
  // re-render periodically so the marker keeps fading out over time, even
  // if this vehicle stops sending new positions (and so its own props never
  // change again, which would otherwise freeze its opacity forever)
  const [, setTick] = useState(0);
  useEffect(() => {
    const id = window.setInterval(
      () => setTick((tick) => tick + 1),
      STALENESS_CHECK_INTERVAL,
    );
    return () => window.clearInterval(id);
  }, []);

  let className = "vehicle-marker";

  const hasHeading = vehicle.heading != null;
  // when the heading is unknown, default to the same rotation as heading=0
  // (north/up) rather than leaving the marker unrotated - the icon is drawn
  // assuming a rotation is always applied, so an unrotated marker appears
  // to be lying on its side
  let rotation = vehicle.heading ?? 0;

  let background = "";
  if (vehicle.vehicle?.css) {
    background = vehicle.vehicle.css;
  }

  if (rotation < 180) {
    rotation -= 90;
    className += " right";
    if (vehicle.vehicle?.right_css) {
      background = vehicle.vehicle.right_css;
    }
  } else {
    rotation -= 270;
  }

  const opacity = getStaleOpacity(vehicle.datetime);

  const liveryId = vehicle.vehicle?.livery;

  if (liveryId) {
    className += ` livery-${liveryId}`;
  } else if (background) {
    // no way to know whether a plain colour list or custom CSS background
    // is light or dark, so default to white text with a black outline,
    // which should be visible against pretty much anything
    className += " white-text";
  }

  if (selected) {
    className += " selected";
  }

  let marker: string | ReactElement = vehicle.service?.line_name || "";

  if (liveryId && liveryId !== 262 && liveryId !== 1502) {
    // not London or Bee Network
    marker = (
      // biome-ignore lint/a11y/noSvgWithoutTitle: not sure what the best title would be
      <svg
        width="24"
        height="16"
        data-vehicle-id={vehicle.id}
        className={className}
        style={opacity < 1 ? { opacity } : undefined}
      >
        <text x="12" y="12">
          {marker}
        </text>
      </svg>
    );
  } else {
    marker = (
      <div
        data-vehicle-id={vehicle.id}
        className={className}
        style={{
          ...(background && { background }),
          ...(opacity < 1 && { opacity }),
        }}
      >
        {marker}
      </div>
    );
  }

  return (
    <Marker
      latitude={vehicle.coordinates[1]}
      longitude={vehicle.coordinates[0]}
      rotation={rotation}
      style={{ zIndex: selected ? 1 : 0 }}
      data-vehicle-id={vehicle.id}
    >
      {marker}
      {hasHeading ? (
        <div className="arrow" data-vehicle-id={vehicle.id} />
      ) : null}
    </Marker>
  );
}

function propsAreEqual(prev: VehicleMarkerProps, props: VehicleMarkerProps) {
  return (
    prev.selected === props.selected &&
    prev.vehicle.datetime === props.vehicle.datetime
  );
}

export default memo(VehicleMarker, propsAreEqual);
