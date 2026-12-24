import { ChartProps } from '@superset-ui/core';
import transformProps from '../../src/plugin/transformProps';

// Superset's own class: it renames the keys of formData to camelCase before
// transformProps sees them, and keeps the names of the controls in rawFormData.
const makeMockChartProps = (overrides: Record<string, any> = {}) => new ChartProps({
  width: 800,
  height: 600,
  formData: {
    display_mode: 'summary_table',
    ...overrides.formData,
  },
  queriesData: overrides.queriesData ?? [{ data: [] }],
} as any);

describe('transformProps', () => {
  it('returns simulated data when query result is empty', () => {
    const result = transformProps(makeMockChartProps() as any);
    expect(result.runs.length).toBeGreaterThan(0);
    expect(result.summaries.length).toBeGreaterThan(0);
  });

  it('passes through width and height', () => {
    const result = transformProps(makeMockChartProps() as any);
    expect(result.width).toBe(800);
    expect(result.height).toBe(600);
  });

  it('passes the display mode on to the component', () => {
    const result = transformProps(makeMockChartProps({ formData: { display_mode: 'timeline' } }));
    expect(result.formData.display_mode).toBe('timeline');
  });

  it('applies pipeline_filter', () => {
    const result = transformProps(makeMockChartProps({
      formData: { display_mode: 'timeline', pipeline_filter: 'lidar', lookback_hours: 168 },
    }) as any);
    expect(result.runs.length).toBeGreaterThan(0);
    for (const r of result.runs) {
      expect(r.pipeline_name.toLowerCase()).toContain('lidar');
    }
  });

  it('applies status_filter', () => {
    const result = transformProps(makeMockChartProps({
      formData: { display_mode: 'timeline', status_filter: 'failure', lookback_hours: 168 },
    }) as any);
    expect(result.runs.length).toBeGreaterThan(0);
    for (const r of result.runs) {
      expect(r.status).toBe('failure');
    }
  });

  it('filters by time and derives summaries before limiting the newest runs', () => {
    const now = Date.now();
    const row = (id: string, minutesAgo: number, status: string) => ({
      run_id: id,
      pipeline_name: 'pipeline',
      triggered_at: new Date(now - minutesAgo * 60_000).toISOString(),
      status,
      steps: [{ step_name: 'extract' }],
    });
    const props = makeMockChartProps({
      formData: { row_limit: 1, lookback_hours: 1, show_steps: false },
      queriesData: [{ data: [
        row('outside', 120, 'failure'),
        row('older', 40, 'failure'),
        row('newest', 10, 'success'),
      ] }],
    });
    const { runs, summaries } = transformProps(props as any);
    expect(runs.map(run => run.run_id)).toEqual(['newest']);
    expect(runs[0].steps).toBeUndefined();
    expect(summaries[0]).toMatchObject({
      total_runs: 2, throughput_per_hour: 2, last_run_status: 'success',
    });
  });

  it('respects row_limit', () => {
    const result = transformProps(makeMockChartProps({
      formData: { display_mode: 'timeline', row_limit: 5 },
    }) as any);
    expect(result.runs).toHaveLength(5);
  });
});
