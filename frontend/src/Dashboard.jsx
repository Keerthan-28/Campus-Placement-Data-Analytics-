import React, { useEffect, useState } from 'react';
import {
  Activity,
  CheckCircle2,
  Cpu,
  Play,
  RefreshCw,
  Search,
  Sparkles,
  TrendingUp,
  Users,
  XCircle,
} from 'lucide-react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { apiRequest } from './api.js';

const COLORS = ['#4f46e5', '#0f766e', '#ea580c', '#9333ea'];

function EmptyState({ children }) {
  return (
    <p className="rounded-lg bg-slate-50 px-4 py-8 text-center text-sm text-slate-500">
      {children}
    </p>
  );
}

function DetailsTable({ columns, rows }) {
  if (!rows.length) return null;
  return (
    <div className="mt-4 overflow-x-auto">
      <table className="w-full text-left text-xs">
        <thead className="bg-slate-50 text-slate-500">
          <tr>{columns.map(([key, label]) => <th className="px-3 py-2 font-medium" key={key}>{label}</th>)}</tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {rows.map((row, index) => (
            <tr key={index}>
              {columns.map(([key]) => <td className="px-3 py-2" key={key}>{row[key] ?? '—'}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function BarChartPanel({
  title,
  data,
  category,
  bars,
  emptyMessage,
  detailColumns = [],
}) {
  const hasValues = data.some((row) => bars.some(
    (bar) => Number.isFinite(row[bar.key]),
  ));
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-5">
      <h2 className="font-semibold">{title}</h2>
      {data.length && hasValues ? (
        <div className="mt-4 h-72" role="img" aria-label={title}>
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={data} margin={{ top: 8, right: 12, bottom: 36, left: 4 }}>
              <CartesianGrid strokeDasharray="3 3" />
              <XAxis dataKey={category} angle={-20} interval={0} textAnchor="end" height={56} />
              <YAxis />
              <Tooltip />
              {bars.length > 1 && <Legend />}
              {bars.map((bar, index) => (
                <Bar
                  dataKey={bar.key}
                  fill={bar.color || COLORS[index % COLORS.length]}
                  key={bar.key}
                  name={bar.name}
                />
              ))}
            </BarChart>
          </ResponsiveContainer>
        </div>
      ) : (
        <div className="mt-4"><EmptyState>{emptyMessage}</EmptyState></div>
      )}
      <DetailsTable columns={detailColumns} rows={data} />
    </section>
  );
}

function AnalyticalResults({ results }) {
  const dimensions = ['branch', 'cohort', 'placement_status', 'grading_scale'];
  const group = (row) => dimensions.map((key) => row[key]).filter(Boolean).join(' / ') || 'All accepted records';
  const placement = results.grouped_placement ?? results.branch_comparison ?? results.cohort_comparison;
  if (placement?.length) {
    const rows = placement.map((row) => ({
      group: group(row), accepted: row.accepted_record_count,
      placed: row.placement_counts?.Placed, rate: row.placement_percentage,
    }));
    return <BarChartPanel title="Placement rate by group" data={rows} category="group"
      bars={[{ key: 'rate', name: 'Placement rate (%)' }]} emptyMessage="No placement rates available."
      detailColumns={[[ 'group', 'Group' ], [ 'accepted', 'Accepted' ], [ 'placed', 'Placed' ], [ 'rate', 'Rate (%)' ]]} />;
  }
  if (results.skill_frequency?.length) {
    return <BarChartPanel title="Skill frequency" data={results.skill_frequency} category="skill"
      bars={[{ key: 'student_count', name: 'Students' }]} emptyMessage="No skills available."
      detailColumns={[[ 'skill', 'Skill' ], [ 'student_count', 'Students' ]]} />;
  }
  const groupedSalary = results.average_salary_comparison?.flatMap((row) => (
    Object.entries(row.average_salary_by_unit ?? {}).map(([unit, mean]) => ({
      group: group(row), unit, mean, count: row.salary_counts_by_unit?.[unit],
    }))
  ));
  const salary = groupedSalary ?? Object.entries(results.salary_statistics ?? {}).map(([unit, row]) => ({ unit, ...row }));
  if (salary.length) {
    const columns = groupedSalary
      ? [['group', 'Group'], ['unit', 'Salary unit'], ['count', 'Records'], ['mean', 'Mean']]
      : [['unit', 'Salary unit'], ['count', 'Records'], ['mean', 'Mean'], ['min', 'Minimum'], ['max', 'Maximum']];
    return <DetailsTable columns={columns} rows={salary} />;
  }
  if (results.placement_counts && results.accepted_record_count > 0) {
    return <PlacementCountsPanel analytics={results} />;
  }
  return <EmptyState>No matching results for this analysis.</EmptyState>;
}

function PlacementCountsPanel({ analytics }) {
  const rows = [
    { name: 'Placed', value: analytics.placement_counts?.Placed || 0 },
    { name: 'Not placed', value: analytics.placement_counts?.['Not Placed'] || 0 },
  ].filter((item) => item.value > 0);
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-5">
      <h2 className="font-semibold">Placement counts</h2>
      {rows.length ? (
        <div className="mt-2 h-64" role="img" aria-label="Placement counts">
          <ResponsiveContainer width="100%" height="100%">
            <PieChart>
              <Pie data={rows} dataKey="value" nameKey="name" outerRadius={88} label>
                {rows.map((entry, index) => (
                  <Cell fill={COLORS[index]} key={entry.name} />
                ))}
              </Pie>
              <Tooltip />
              <Legend />
            </PieChart>
          </ResponsiveContainer>
        </div>
      ) : (
        <div className="mt-4"><EmptyState>No placement outcomes match the selected filters.</EmptyState></div>
      )}
    </section>
  );
}

function SelectFilter({ label, value, options, onChange }) {
  return (
    <label className="block text-sm font-medium">
      {label}
      <select
        className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2"
        onChange={(event) => onChange(event.target.value)}
        value={value}
      >
        <option value="">All</option>
        {options.map((option) => (
          <option key={option} value={option}>{option}</option>
        ))}
      </select>
    </label>
  );
}

function ModelSummary({ models, predictionSummary }) {
  return (
    <section className="rounded-xl border border-slate-200 bg-white p-5">
      <h2 className="font-semibold">Placement predictions</h2>
      <dl className="mt-4 grid gap-3 text-sm sm:grid-cols-3">
        <div>
          <dt className="text-slate-500">Saved predictions</dt>
          <dd className="mt-1 text-xl font-semibold">{predictionSummary?.prediction_count ?? 0}</dd>
        </div>
        <div>
          <dt className="text-slate-500">Predicted placed / not placed</dt>
          <dd className="mt-1 font-medium">
            {predictionSummary?.predicted_placed_count ?? 0} / {predictionSummary?.predicted_not_placed_count ?? 0}
          </dd>
        </div>
        <div>
          <dt className="text-slate-500">Mean placement probability</dt>
          <dd className="mt-1 font-medium">
            {predictionSummary?.mean_placement_probability == null
              ? 'Unavailable'
              : `${(predictionSummary.mean_placement_probability * 100).toFixed(1)}%`}
          </dd>
        </div>
      </dl>
      {models.length ? (
        <div className="mt-5 space-y-3">
          {models.map((model) => {
            const metrics = model.metrics || {};
            const isClassifier = metrics.task === 'placement_classification';
            const metricText = isClassifier
              ? `Accuracy ${metrics.accuracy?.toFixed(3) ?? '—'} · precision ${metrics.precision?.toFixed(3) ?? '—'} · recall ${metrics.recall?.toFixed(3) ?? '—'} · F1 ${metrics.f1?.toFixed(3) ?? '—'}`
              : `MAE ${metrics.mae?.toFixed(2) ?? '—'} · RMSE ${metrics.rmse?.toFixed(2) ?? '—'} · R² ${metrics.r_squared?.toFixed(3) ?? '—'} ${metrics.salary_unit || ''}`;
            return (
              <article className="rounded-lg border border-slate-100 bg-slate-50 p-4" key={model.id}>
                <div className="flex flex-wrap justify-between gap-2">
                  <h3 className="font-medium">{model.algorithm}</h3>
                  <span className="font-mono text-xs text-slate-500">{model.version}</span>
                </div>
                <p className="mt-2 text-sm text-slate-700">{metricText}</p>
                <p className="mt-1 text-xs text-slate-500">
                  {metrics.training_data_count ?? 0} training · {metrics.held_out_test_count ?? 0} held out
                  {metrics.cross_validation?.method ? ` · ${metrics.cross_validation.method} (${metrics.cross_validation.n_splits}-fold)` : ''}
                </p>
                {metrics.baseline_comparison?.held_out_test && (
                  <p className="mt-1 text-xs text-slate-600">
                    Baselines (held-out): {Object.entries(metrics.baseline_comparison.held_out_test)
                      .map(([name, vals]) => {
                        const score = isClassifier ? vals.f1 ?? vals.accuracy : vals.r_squared;
                        const label = isClassifier ? 'F1' : 'R²';
                        return `${name.replaceAll('_', ' ')} ${label} ${score != null ? Number(score).toFixed(3) : '—'}`;
                      })
                      .join(' · ')}
                  </p>
                )}
                {metrics.grouped_permutation_importance?.length > 0 && (
                  <p className="mt-2 text-xs text-slate-600">
                    Grouped permutation importance: {metrics.grouped_permutation_importance
                      .map((item) => `${item.feature} ${Number(item.importance_mean).toFixed(3)}`)
                      .join(' · ')}
                  </p>
                )}
              </article>
            );
          })}
        </div>
      ) : (
        <div className="mt-4">
          <EmptyState>No trained prediction models are available yet. Models require sufficient accepted labeled records.</EmptyState>
        </div>
      )}
    </section>
  );
}

export function DashboardPage({ csrfToken }) {
  const [status, setStatus] = useState(null);
  const [analytics, setAnalytics] = useState(null);
  const [models, setModels] = useState([]);
  const [predictionSummary, setPredictionSummary] = useState(null);
  const [insightSnapshot, setInsightSnapshot] = useState(null);
  const [requirements, setRequirements] = useState([]);
  const [requirementResults, setRequirementResults] = useState({});
  const [requirementRunError, setRequirementRunError] = useState('');
  const [filters, setFilters] = useState({
    branch: '',
    cohort: '',
    placement_status: '',
    grading_scale: '',
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [query, setQuery] = useState('');
  const [queryResult, setQueryResult] = useState(null);
  const [queryError, setQueryError] = useState('');
  const [queryPending, setQueryPending] = useState(false);

  async function refresh() {
    setLoading(true);
    setError('');
    const params = new URLSearchParams(
      Object.entries(filters).filter(([, value]) => value),
    );
    const encodedFilters = params.toString();
    const suffix = encodedFilters ? `?${encodedFilters}` : '';
    try {
      const [api, database, summary, latestInsights, availableModels, predictions, savedRequirements] = await Promise.all([
        apiRequest('/api/health'),
        apiRequest('/api/ready'),
        apiRequest(`/api/analytics/summary${suffix}`),
        apiRequest('/api/analytics/insights'),
        apiRequest('/api/predictions/models'),
        apiRequest('/api/predictions/summary'),
        apiRequest('/api/requirements'),
      ]);
      setStatus({ api: api.status, database: database.database });
      setAnalytics(summary);
      setInsightSnapshot(latestInsights);
      setModels(availableModels);
      setPredictionSummary(predictions);
      setRequirements(savedRequirements);
    } catch (requestError) {
      setError(requestError.message);
      setStatus(null);
      setAnalytics(null);
      setInsightSnapshot(null);
      setModels([]);
      setPredictionSummary(null);
      setRequirements([]);
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    refresh();
  }, [filters.branch, filters.cohort, filters.placement_status, filters.grading_scale]);

  async function submitQuery(event) {
    event.preventDefault();
    setQueryError('');
    setQueryResult(null);
    setQueryPending(true);
    try {
      setQueryResult(await apiRequest('/api/analytics/query', {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({ request_text: query }),
      }));
    } catch (requestError) {
      setQueryError(requestError.message);
    } finally {
      setQueryPending(false);
    }
  }

  async function runRequirement(requirementId) {
    setRequirementRunError('');
    try {
      const result = await apiRequest(`/api/requirements/${requirementId}/execute`, {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken },
      });
      setRequirementResults((current) => ({ ...current, [requirementId]: result }));
    } catch (requestError) {
      setRequirementRunError(requestError.message);
    }
  }

  const byBranch = (analytics?.by_branch || []).map((row) => ({
    branch: row.branch,
    accepted_record_count: row.accepted_record_count,
    placed: row.placement_counts?.Placed || 0,
    not_placed: row.placement_counts?.['Not Placed'] || 0,
    placement_percentage: row.placement_percentage,
  }));
  const byCohort = (analytics?.by_cohort || []).map((row) => ({
    cohort: row.cohort,
    accepted_record_count: row.accepted_record_count,
    placed: row.placement_counts?.Placed || 0,
    not_placed: row.placement_counts?.['Not Placed'] || 0,
    placement_percentage: row.placement_percentage,
  }));
  const salaries = Object.entries(analytics?.salary_statistics || {}).map(
    ([unit, values]) => ({ unit, ...values }),
  );
  const cgpa = Object.entries(analytics?.cgpa_statistics_by_grading_scale || {}).map(
    ([grading_scale, values]) => ({ grading_scale, ...values }),
  );
  const approvedRequirements = requirements.filter((item) => item.status === 'approved');

  function updateFilter(field, value) {
    setFilters((current) => ({ ...current, [field]: value }));
  }

  return (
    <section className="max-w-7xl">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold">Placement analytics dashboard</h1>
          <p className="mt-2 max-w-3xl text-sm text-slate-600">
            Accepted records only. Repeated students are counted once using their latest accepted record. Salary units and grading scales remain separate.
          </p>
        </div>
        <button
          className="inline-flex items-center gap-2 rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium disabled:opacity-50"
          disabled={loading}
          onClick={refresh}
          type="button"
        >
          <RefreshCw aria-hidden="true" className={`h-4 w-4 ${loading ? 'animate-spin' : ''}`} />
          <span>{loading ? 'Refreshing…' : 'Refresh'}</span>
        </button>
      </div>

      <section className="mt-5 rounded-xl border border-slate-200 bg-white p-5">
        <h2 className="flex items-center gap-2 font-semibold">
          <Activity aria-hidden="true" className="h-4 w-4 text-indigo-700" />
          <span>System status</span>
        </h2>
        {error && <p role="alert" className="mt-3 text-sm text-red-800">{error}</p>}
        {status ? (
          <dl className="mt-3 grid gap-4 sm:grid-cols-3">
            <div><dt className="text-sm text-slate-500">FastAPI</dt><dd className="mt-1 font-medium">{status.api === 'ok' ? 'Reachable' : 'Unavailable'}</dd></div>
            <div><dt className="text-sm text-slate-500">PostgreSQL</dt><dd className="mt-1 font-medium">{status.database}</dd></div>
            <div><dt className="text-sm text-slate-500">Filtered accepted records</dt><dd className="mt-1 font-medium">{analytics?.accepted_record_count ?? '—'}</dd></div>
          </dl>
        ) : loading ? (
          <p className="mt-3 text-sm text-slate-600" role="status">Loading dashboard data…</p>
        ) : null}
      </section>

      <section className="mt-5 rounded-xl border border-slate-200 bg-white p-5">
        <h2 className="font-semibold">Dashboard filters</h2>
        <div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {[
            ['branch', 'Branch'],
            ['cohort', 'Cohort'],
            ['placement_status', 'Placement status'],
            ['grading_scale', 'Grading scale'],
          ].map(([field, label]) => (
            <SelectFilter
              key={field}
              label={label}
              onChange={(value) => updateFilter(field, value)}
              options={analytics?.filter_options?.[field] || []}
              value={filters[field]}
            />
          ))}
        </div>
      </section>

      {loading && !analytics ? (
        <p className="mt-6 text-sm text-slate-600" role="status">Loading verified analytics…</p>
      ) : analytics ? (
        <>
          {analytics.accepted_record_count === 0 && (
            <p className="mt-5 rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900" role="status">
              No accepted placement records match the current filters. Upload and complete review of a dataset to populate analytics.
            </p>
          )}

          <div className="mt-5 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            {[
              ['Unique accepted students', analytics.unique_student_count, Users],
              ['Placement rate', analytics.placement_percentage == null ? 'Unavailable' : `${analytics.placement_percentage}%`, TrendingUp],
              ['Placed', analytics.placement_counts?.Placed || 0, CheckCircle2],
              ['Not placed', analytics.placement_counts?.['Not Placed'] || 0, XCircle],
            ].map(([label, value, KpiIcon]) => (
              <article className="rounded-xl border border-slate-200 bg-white p-5" key={label}>
                <div className="flex items-center justify-between gap-2 text-slate-500">
                  <p className="text-sm">{label}</p>
                  <KpiIcon aria-hidden="true" className="h-4 w-4 text-indigo-600" />
                </div>
                <p className="mt-2 text-2xl font-semibold">{value}</p>
              </article>
            ))}
          </div>

          <div className="mt-5 grid gap-5 lg:grid-cols-2">
            <PlacementCountsPanel analytics={analytics} />
            <BarChartPanel
              title="Placement by branch"
              data={byBranch}
              category="branch"
              bars={[{ key: 'placement_percentage', name: 'Placement %' }]}
              detailColumns={[
                ['branch', 'Branch'],
                ['accepted_record_count', 'Accepted'],
                ['placed', 'Placed'],
                ['not_placed', 'Not placed'],
                ['placement_percentage', 'Rate %'],
              ]}
              emptyMessage="No branch-level placement data is available."
            />
            <BarChartPanel
              title="Placement by cohort"
              data={byCohort}
              category="cohort"
              bars={[{ key: 'placed', name: 'Placed' }, { key: 'not_placed', name: 'Not placed' }]}
              detailColumns={[
                ['cohort', 'Cohort'],
                ['accepted_record_count', 'Accepted'],
                ['placed', 'Placed'],
                ['not_placed', 'Not placed'],
                ['placement_percentage', 'Rate %'],
              ]}
              emptyMessage="No cohort-level placement data is available."
            />
            <BarChartPanel
              title="Average annual salary by confirmed unit"
              data={salaries}
              category="unit"
              bars={[{ key: 'mean', name: 'Average salary' }]}
              detailColumns={[
                ['unit', 'Salary unit'],
                ['count', 'Records'],
                ['mean', 'Mean'],
                ['min', 'Minimum'],
                ['max', 'Maximum'],
              ]}
              emptyMessage="No confirmed salary values and units are available."
            />
            <BarChartPanel
              title="Average CGPA by grading scale"
              data={cgpa}
              category="grading_scale"
              bars={[{ key: 'mean', name: 'Average CGPA' }]}
              detailColumns={[
                ['grading_scale', 'Grading scale'],
                ['count', 'Records'],
                ['mean', 'Mean'],
                ['min', 'Minimum'],
                ['max', 'Maximum'],
              ]}
              emptyMessage="No confirmed CGPA values and grading scales are available."
            />
            <BarChartPanel
              title="Most common skills"
              data={(analytics.skill_frequency || []).slice(0, 12)}
              category="skill"
              bars={[{ key: 'student_count', name: 'Students' }]}
              detailColumns={[
                ['skill', 'Skill'],
                ['student_count', 'Students'],
              ]}
              emptyMessage={analytics.skills_available === false
                ? 'Unavailable in the current dataset (no skill values provided).'
                : 'No accepted skill values are available.'}
            />
            <section className="rounded-xl border border-slate-200 bg-white p-5">
              <div className="flex items-center justify-between gap-2">
                <h2 className="font-semibold">Internship statistics</h2>
                {!analytics.internship_statistics?.available && (
                  <span className="rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-600">
                    Unavailable
                  </span>
                )}
              </div>
              {analytics.internship_statistics?.available && analytics.internship_statistics.participation && (
                <dl className="mt-4 grid grid-cols-2 gap-4 text-sm">
                  <div><dt className="text-slate-500">With internship experience</dt><dd className="mt-1 text-lg font-semibold">{analytics.internship_statistics.participation.with_internship}</dd></div>
                  <div><dt className="text-slate-500">Without internship experience</dt><dd className="mt-1 text-lg font-semibold">{analytics.internship_statistics.participation.without_internship}</dd></div>
                  {analytics.internship_statistics.participation.unknown > 0 && (
                    <div><dt className="text-slate-500">Unknown</dt><dd className="mt-1 font-medium">{analytics.internship_statistics.participation.unknown}</dd></div>
                  )}
                </dl>
              )}
              {analytics.internship_statistics?.count > 0 && (
                <dl className="mt-4 grid grid-cols-2 gap-4 text-sm">
                  <div><dt className="text-slate-500">Records with internship counts</dt><dd className="mt-1 text-lg font-semibold">{analytics.internship_statistics.count}</dd></div>
                  <div><dt className="text-slate-500">Average</dt><dd className="mt-1 text-lg font-semibold">{analytics.internship_statistics.mean ?? 'Unavailable'}</dd></div>
                  <div><dt className="text-slate-500">Minimum</dt><dd className="mt-1 font-medium">{analytics.internship_statistics.min ?? 'Unavailable'}</dd></div>
                  <div><dt className="text-slate-500">Maximum</dt><dd className="mt-1 font-medium">{analytics.internship_statistics.max ?? 'Unavailable'}</dd></div>
                </dl>
              )}
              {!analytics.internship_statistics?.available && (
                <div className="mt-4">
                  <EmptyState>Unavailable in the current dataset (no internship values provided).</EmptyState>
                </div>
              )}
            </section>
            <ModelSummary models={models} predictionSummary={predictionSummary} />
          </div>

          <section className="mt-5 rounded-xl border border-indigo-100 bg-indigo-50 p-5">
            <h2 className="flex items-center gap-2 font-semibold">
              <Sparkles aria-hidden="true" className="h-4 w-4 text-indigo-700" />
              <span>Latest verified AI insight</span>
            </h2>
            {insightSnapshot?.insights?.explanation ? (
              <>
                <p className="mt-2 text-sm text-slate-700">{insightSnapshot.insights.explanation}</p>
                {insightSnapshot.insights.caveats?.length > 0 && (
                  <ul className="mt-3 list-disc space-y-1 pl-5 text-xs text-slate-600">
                    {insightSnapshot.insights.caveats.map((caveat) => <li key={caveat}>{caveat}</li>)}
                  </ul>
                )}
                <p className="mt-3 text-xs text-slate-500">
                  Source: {insightSnapshot.insights.source || 'unavailable'}
                  {insightSnapshot.created_at ? ` · ${new Date(insightSnapshot.created_at).toLocaleString()}` : ''}
                </p>
              </>
            ) : <div className="mt-3"><EmptyState>No published insight is available yet.</EmptyState></div>}
          </section>

          {approvedRequirements.length > 0 && (
            <section className="mt-5 rounded-xl border border-slate-200 bg-white p-5">
              <h2 className="font-semibold">Approved analytical configurations</h2>
              <div className="mt-3 space-y-3">
                {approvedRequirements.map((item) => {
                  const published = (insightSnapshot?.approved_requirement_results || []).find(
                    (entry) => entry.requirement_id === item.id,
                  );
                  const displayed = requirementResults[item.id]?.result?.results ?? published?.results;
                  return (
                    <article className="rounded-lg border border-slate-100 p-4" key={item.id}>
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div>
                          <h3 className="font-medium">{item.title} · v{item.version}</h3>
                          <p className="mt-1 text-sm text-slate-600">{item.specification.interpretation}</p>
                        </div>
                        <button
                          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-700 px-3 py-2 text-sm font-semibold text-white"
                          onClick={() => runRequirement(item.id)}
                          type="button"
                        >
                          <Play aria-hidden="true" className="h-3.5 w-3.5" />
                          <span>Run approved analysis</span>
                        </button>
                      </div>
                      {displayed && (
                        <div className="mt-3">
                          {!requirementResults[item.id] && published && (
                            <p className="mb-1 text-xs text-slate-500">
                              Latest published upload result ({published.accepted_record_count} accepted records)
                            </p>
                          )}
                          <AnalyticalResults results={displayed} />
                        </div>
                      )}
                    </article>
                  );
                })}
              </div>
              {requirementRunError && <p className="mt-3 text-sm text-red-800" role="alert">{requirementRunError}</p>}
            </section>
          )}

          <form className="mt-5 rounded-xl border border-slate-200 bg-white p-5" onSubmit={submitQuery}>
            <h2 className="flex items-center gap-2 font-semibold">
              <Search aria-hidden="true" className="h-4 w-4 text-indigo-700" />
              <span>Ask for a supported analysis</span>
            </h2>
            <p className="mt-1 text-sm text-slate-600">Qwen selects an approved read-only analytics tool. Requests are never executed as SQL.</p>
            <label className="mt-4 block text-sm font-medium">
              Analytical question
              <input
                className="mt-2 w-full rounded-lg border border-slate-300 px-3 py-2.5"
                maxLength={3000}
                onChange={(event) => setQuery(event.target.value)}
                required
                value={query}
              />
            </label>
            {queryError && <p className="mt-3 text-sm text-red-800" role="alert">{queryError}</p>}
            <button className="mt-4 inline-flex items-center gap-2 rounded-lg bg-indigo-700 px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-50" disabled={queryPending} type="submit">
              <Cpu aria-hidden="true" className="h-4 w-4" />
              <span>{queryPending ? 'Analyzing…' : 'Analyze question'}</span>
            </button>
            {queryResult && (
              <div className="mt-4">
                <p className="text-sm font-medium">{queryResult.selection.tool_name}</p>
                <AnalyticalResults results={queryResult.result.results} />
              </div>
            )}
          </form>
        </>
      ) : null}
    </section>
  );
}

export function RequirementsPage({ csrfToken }) {
  const [title, setTitle] = useState('');
  const [requestText, setRequestText] = useState('');
  const [requirements, setRequirements] = useState([]);
  const [proposal, setProposal] = useState(null);
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);

  async function refresh() {
    try {
      setRequirements(await apiRequest('/api/requirements'));
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  useEffect(() => { refresh(); }, []);

  async function submit(event) {
    event.preventDefault();
    setPending(true);
    setError('');
    setProposal(null);
    try {
      const created = await apiRequest('/api/requirements', {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({ title, request_text: requestText }),
      });
      setProposal(created);
      setTitle('');
      setRequestText('');
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setPending(false);
    }
  }

  return (
    <section className="max-w-4xl">
      <h1 className="text-2xl font-semibold">Analytical requirements</h1>
      <p className="mt-2 text-sm text-slate-600">
        Qwen proposes a supported analysis and filters. An authorized reviewer must approve it before it becomes executable.
      </p>
      <form className="mt-5 space-y-4 rounded-xl border border-slate-200 bg-white p-5" onSubmit={submit}>
        <label className="block text-sm font-medium">
          Configuration title
          <input
            className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2"
            maxLength={200}
            onChange={(event) => setTitle(event.target.value)}
            required
            value={title}
          />
        </label>
        <label className="block text-sm font-medium">
          Describe the analysis
          <textarea
            className="mt-1 min-h-28 w-full rounded-lg border border-slate-300 px-3 py-2"
            maxLength={3000}
            onChange={(event) => setRequestText(event.target.value)}
            required
            value={requestText}
          />
        </label>
        {error && <p className="text-sm text-red-800" role="alert">{error}</p>}
        <button className="rounded-lg bg-indigo-700 px-4 py-2.5 text-sm font-semibold text-white disabled:opacity-50" disabled={pending} type="submit">
          {pending ? 'Interpreting with Qwen…' : 'Submit for reviewer approval'}
        </button>
      </form>
      {proposal && (
        <section className="mt-5 rounded-xl border border-indigo-100 bg-indigo-50 p-5">
          <h2 className="font-semibold">Saved proposal · {proposal.status}</h2>
          <p className="mt-2 text-sm">{proposal.specification.interpretation}</p>
          {proposal.specification.needs_clarification && (
            <ul className="mt-2 list-disc pl-5 text-sm text-amber-900">
              {proposal.specification.clarification_questions.map((question) => <li key={question}>{question}</li>)}
            </ul>
          )}
        </section>
      )}
      <section className="mt-6">
        <h2 className="text-lg font-semibold">Saved configurations</h2>
        {requirements.length ? (
          <div className="mt-3 space-y-3">
            {requirements.map((item) => (
              <article className="rounded-xl border border-slate-200 bg-white p-4" key={item.id}>
                <div className="flex flex-wrap justify-between gap-2">
                  <h3 className="font-medium">{item.title} · v{item.version}</h3>
                  <span className="text-xs uppercase text-slate-500">{item.status}</span>
                </div>
                <p className="mt-2 text-sm text-slate-600">{item.specification.interpretation}</p>
              </article>
            ))}
          </div>
        ) : <div className="mt-3"><EmptyState>No analytical configurations have been submitted.</EmptyState></div>}
      </section>
    </section>
  );
}

export function RequirementApprovalsPage({ csrfToken }) {
  const [requirements, setRequirements] = useState([]);
  const [error, setError] = useState('');
  const [pendingId, setPendingId] = useState('');

  async function refresh() {
    setError('');
    try {
      setRequirements(await apiRequest('/api/requirements'));
    } catch (requestError) {
      setError(requestError.message);
    }
  }

  useEffect(() => { refresh(); }, []);

  async function decide(item, decision) {
    setPendingId(item.id);
    setError('');
    try {
      await apiRequest(`/api/requirements/${item.id}/decision`, {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({ decision }),
      });
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setPendingId('');
    }
  }

  const pending = requirements.filter((item) => item.status === 'pending');
  return (
    <section className="max-w-5xl">
      <h1 className="text-2xl font-semibold">Requirement approvals</h1>
      <p className="mt-2 text-sm text-slate-600">Review structured proposals before they are stored as active analytical configurations.</p>
      {error && <p className="mt-4 text-sm text-red-800" role="alert">{error}</p>}
      {pending.length ? (
        <div className="mt-5 space-y-4">
          {pending.map((item) => {
            const spec = item.specification;
            const approvable = spec.supported && !spec.needs_clarification;
            return (
              <article className="rounded-xl border border-slate-200 bg-white p-5" key={item.id}>
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <h2 className="font-semibold">{item.title} · v{item.version}</h2>
                    <p className="mt-1 text-sm text-slate-600">{item.request_text}</p>
                  </div>
                  <span className={`rounded-full px-2.5 py-1 text-xs font-medium ${approvable ? 'bg-emerald-50 text-emerald-800' : 'bg-amber-50 text-amber-900'}`}>
                    {approvable ? 'Supported' : 'Needs clarification or unsupported'}
                  </span>
                </div>
                <p className="mt-3 text-sm">{spec.interpretation}</p>
                <dl className="mt-3 grid gap-3 text-sm sm:grid-cols-2">
                  <div><dt className="text-slate-500">Analysis</dt><dd>{spec.analysis_type}</dd></div>
                  <div><dt className="text-slate-500">Grouped by</dt><dd>{spec.group_by.join(', ') || 'Overall'}</dd></div>
                </dl>
                {spec.filters.length > 0 && (
                  <p className="mt-2 text-xs text-slate-600">
                    Filters: {spec.filters.map((filter) => `${filter.field} ${filter.operator} ${Array.isArray(filter.value) ? filter.value.join(', ') : filter.value}`).join(' · ')}
                  </p>
                )}
                {spec.clarification_questions.length > 0 && (
                  <ul className="mt-2 list-disc pl-5 text-sm text-amber-900">
                    {spec.clarification_questions.map((question) => <li key={question}>{question}</li>)}
                  </ul>
                )}
                <div className="mt-4 flex gap-3">
                  <button
                    className="rounded-lg bg-emerald-700 px-4 py-2 text-sm font-semibold text-white disabled:opacity-50"
                    disabled={!approvable || pendingId === item.id}
                    onClick={() => decide(item, 'approve')}
                    type="button"
                  >
                    Approve
                  </button>
                  <button
                    className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-semibold disabled:opacity-50"
                    disabled={pendingId === item.id}
                    onClick={() => decide(item, 'reject')}
                    type="button"
                  >
                    Reject
                  </button>
                </div>
              </article>
            );
          })}
        </div>
      ) : !error ? (
        <div className="mt-5"><EmptyState>No pending analytical requirements.</EmptyState></div>
      ) : null}
    </section>
  );
}
