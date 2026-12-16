// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

/** The largest US state FIPS code (US territories included); larger numeric ids can only be countries. */
const MAX_US_FIPS = 78;

/**
 * Flint picks a choropleth's base map from its ids, and treats any bare number as a US state FIPS code,
 * so a world map keyed by ISO 3166-1 numeric codes (4 = Afghanistan, … 894 = Zambia) is drawn as US
 * states. Unless the chart already chose a region, an id beyond the FIPS range selects the world map.
 */
export function choroplethRegion(chartType: string, encodings: Record<string, { field?: string } | undefined>,
    rows: Record<string, unknown>[], chartProperties?: Record<string, unknown>): Record<string, unknown> | undefined {
    if (chartType !== 'Choropleth' || (chartProperties?.region && chartProperties.region !== 'auto')) return chartProperties;
    const field = encodings.id?.field;
    if (!field) return chartProperties;
    const countryCodes = rows.some(row => {
        const value = row[field];
        const number = typeof value === 'number' ? value : typeof value === 'string' && /^\d+$/.test(value.trim()) ? Number(value) : NaN;
        return Number.isFinite(number) && number > MAX_US_FIPS;
    });
    return countryCodes ? { ...chartProperties, region: 'world' } : chartProperties;
}

/** Light grey for places with no value, so a map keeps its land where data is missing. */
export const NO_DATA_FILL = '#e4e6e8';

/**
 * A choropleth joins its rows into the map's shapes; a shape with no row gets an empty value, which
 * Vega-Lite filters out, so countries without data vanish and the map loses its outline. Keep them and
 * draw them in a quiet grey instead. Mutates and returns the (Vega-Lite) spec.
 *
 * Flint 1.1+ already keeps unmatched regions: its map templates condition the fill for a missing
 * value and mark the shapes `invalid: null`, over the named boundaries a chart chooses with
 * `chartProperties.boundaries` (the World Bank set by default). What remains here is this app's own
 * choices on top: the no-data fill is this app's grey rather than the theme's, and a log colour scale
 * is flattened (below). A spec Flint did not condition gets the condition added in the shape Flint
 * 1.0's output needed. The app's old Antarctica filter is gone too, and needs no replacement: it
 * only matched the 1.0-era top-level world-110m data shape, which no current caller produces (both
 * call sites wrap fresh assembleVegaLite output). Whether Antarctica is drawn is now Flint's own
 * choice: its world frame adds its own `datum.id !== 10` filter for the default frame, but keeps
 * Antarctica when the fit is 'whole', on globe projections, or when the data names it.
 */
export function keepUnmatchedRegions<T extends Record<string, any>>(spec: T): T {
    const visit = (node: Record<string, any>) => {
        const mark = node.mark;
        const isGeo = mark === 'geoshape' || mark?.type === 'geoshape';
        const color = node.encoding?.color;
        if (isGeo && color?.field) {
            node.mark = { ...(typeof mark === 'string' ? { type: mark } : mark), invalid: null };
            // A log colour scale reads as "0.01, 1, 100" to most readers and lets a near-zero report
            // set the whole map's range; shade by the plain value instead.
            if (color.scale?.type === 'log' || color.scale?.type === 'symlog') {
                const { type: _type, ...scale } = color.scale;
                color.scale = scale;
            }
            const ref = `datum[${JSON.stringify(color.field)}]`;
            const conditions: Record<string, any>[] = color.condition === undefined ? []
                : Array.isArray(color.condition) ? color.condition : [color.condition];
            // Flint's no-data condition is the one testing the value for validity; restate its fill
            // in this app's grey. Any other conditions a chart carries are left as they are.
            const noData = conditions.find(c => typeof c?.test === 'string' && c.test.includes(`!isValid(${ref})`));
            if (noData) {
                noData.value = NO_DATA_FILL;
            } else {
                node.encoding.color = { ...color, condition: [{ test: `${ref} === null || !isValid(${ref}) || !isFinite(+${ref})`, value: NO_DATA_FILL }, ...conditions] };
            }
        }
        for (const child of node.layer ?? []) visit(child);
    };
    visit(spec);
    return spec;
}
