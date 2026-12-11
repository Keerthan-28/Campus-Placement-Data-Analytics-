import React, { useEffect, useState } from 'react';
import { AlertTriangle, CheckCircle2, Save } from 'lucide-react';

import { apiRequest } from './api.js';

function draftFromRecord(record) {
  const data = record.normalized_data || {};
  return {
    student_id: data.student_id ?? '',
    cohort: data.cohort ?? '',
    branch: data.branch ?? '',
    cgpa: data.cgpa ?? '',
    grading_scale: data.grading_scale ?? '',
    internship_count: data.internship_count ?? '',
    skills: Array.isArray(data.skills) ? data.skills.join(', ') : '',
    placement_status: data.placement_status ?? '',
    annual_salary: data.annual_salary ?? '',
    annual_salary_unit: data.annual_salary_unit ?? '',
  };
}

function optionalNumber(value, label, integer = false) {
  const trimmed = String(value ?? '').trim();
  if (trimmed === '') return null;
  const number = Number(trimmed);
  if (!Number.isFinite(number) || (integer && !Number.isInteger(number))) {
    throw new Error(`${label} must be a valid ${integer ? 'whole ' : ''}number.`);
  }
  return number;
}

function optionalSkills(value) {
  const trimmed = String(value ?? '').trim();
  if (trimmed === '') return null;
  const normalized = trimmed.toLowerCase();
  if (['none', 'no skills', 'no_skills', 'nil', 'zero'].includes(normalized)) {
    return [];
  }
  const items = trimmed.split(/[,;|\n]+/).map((skill) => skill.trim()).filter(Boolean);
  return items.length ? items : null;
}

export default function ValidationReview({ csrfToken }) {
  const [records, setRecords] = useState([]);
  const [total, setTotal] = useState(0);
  const [drafts, setDrafts] = useState({});
  const [loading, setLoading] = useState(true);
  const [savingId, setSavingId] = useState(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  async function refresh() {
    setError('');
    const result = await apiRequest('/api/validation/review-queue?limit=100');
    setRecords(result.records);
    setTotal(result.total);
    setDrafts(Object.fromEntries(
      result.records.map((record) => [record.id, draftFromRecord(record)]),
    ));
  }

  useEffect(() => {
    refresh()
      .catch((requestError) => setError(requestError.message))
      .finally(() => setLoading(false));
  }, []);

  function updateDraft(recordId, field, value) {
    setDrafts((current) => ({
      ...current,
      [recordId]: { ...current[recordId], [field]: value },
    }));
  }

  async function saveCorrection(event, record) {
    event.preventDefault();
    setSavingId(record.id);
    setError('');
    setNotice('');
    try {
      const draft = drafts[record.id];
      const corrections = {
        student_id: draft.student_id.trim(),
        cohort: draft.cohort.trim() || null,
        branch: draft.branch.trim() || null,
        cgpa: optionalNumber(draft.cgpa, 'CGPA'),
        grading_scale: draft.grading_scale.trim() || null,
        internship_count: optionalNumber(draft.internship_count, 'Internship count', true),
        skills: optionalSkills(draft.skills),
        placement_status: draft.placement_status || null,
        annual_salary: optionalNumber(draft.annual_salary, 'Annual salary'),
        annual_salary_unit: draft.annual_salary_unit || null,
      };
      const updated = await apiRequest(`/api/validation/records/${record.id}`, {
        method: 'PATCH',
        headers: { 'X-CSRF-Token': csrfToken },
        body: JSON.stringify({ corrections }),
      });
      setNotice(
        updated.classification === 'valid'
          ? 'Record accepted and student details saved.'
          : `Correction saved. Record status: ${updated.classification.replaceAll('_', ' ')}.`,
      );
      await refresh();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setSavingId(null);
    }
  }

  return (
    <section className="max-w-6xl">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">Validation review</h1>
          <p className="mt-2 text-slate-600">
            Resolve uncertain or invalid placement rows before they are accepted.
          </p>
        </div>
        <button
          className="rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium"
          onClick={() => refresh().catch((requestError) => setError(requestError.message))}
          type="button"
        >
          Refresh
        </button>
      </div>

      {error && <p className="mt-4 rounded-lg bg-red-50 p-3 text-sm text-red-800" role="alert">{error}</p>}
      {notice && <p className="mt-4 rounded-lg bg-emerald-50 p-3 text-sm text-emerald-800" role="status">{notice}</p>}
      <p className="mt-5 text-sm text-slate-600">{total} records need review.</p>

      {loading && <p className="mt-5 text-sm text-slate-600" role="status">Loading validation queue…</p>}
      {!loading && records.length === 0 && (
        <p className="mt-5 rounded-xl border border-slate-200 bg-white p-5 text-slate-600">
          No records currently require review.
        </p>
      )}

      <div className="mt-5 space-y-5">
        {records.map((record) => {
          const draft = drafts[record.id] || draftFromRecord(record);
          return (
            <article className="rounded-xl border border-slate-200 bg-white p-5" key={record.id}>
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="font-semibold">{record.upload_filename}</h2>
                  <p className="mt-1 text-sm text-slate-500">
                    Sheet: {record.source_sheet} · Source row: {record.source_row_number}
                  </p>
                </div>
                <span className="rounded-full bg-amber-50 px-3 py-1 text-xs font-medium capitalize text-amber-900">
                  {record.classification.replaceAll('_', ' ')}
                </span>
              </div>

              <ul className="mt-4 space-y-2 rounded-lg bg-amber-50 p-4 text-sm text-amber-950">
                {record.validation_reasons.map((reason, index) => (
                  <li key={`${reason.issue_code}-${index}`}>
                    <strong>{reason.issue_code}:</strong> {reason.message}
                  </li>
                ))}
              </ul>

              <details className="mt-4">
                <summary className="cursor-pointer text-sm font-medium text-slate-700">
                  Original source values
                </summary>
                <dl className="mt-3 grid gap-2 rounded-lg bg-slate-50 p-4 text-sm sm:grid-cols-2">
                  {(record.raw_data?.columns || []).map((column) => (
                    <div key={`${column.column_index}-${column.column_name}`}>
                      <dt className="text-slate-500">{column.column_name || `Column ${column.column_index + 1}`}</dt>
                      <dd className="mt-0.5 break-words font-medium">
                        {column.value == null ? '—' : String(column.value)}
                      </dd>
                    </div>
                  ))}
                </dl>
              </details>

              <form className="mt-5 grid gap-4 sm:grid-cols-2 lg:grid-cols-3" onSubmit={(event) => saveCorrection(event, record)}>
                <label className="text-sm font-medium">
                  Student ID
                  <input
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2"
                    onChange={(event) => updateDraft(record.id, 'student_id', event.target.value)}
                    required
                    value={draft.student_id}
                  />
                </label>
                <label className="text-sm font-medium">
                  Cohort
                  <input className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" onChange={(event) => updateDraft(record.id, 'cohort', event.target.value)} value={draft.cohort} />
                </label>
                <label className="text-sm font-medium">
                  Branch
                  <input className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" onChange={(event) => updateDraft(record.id, 'branch', event.target.value)} value={draft.branch} />
                </label>
                <label className="text-sm font-medium">
                  CGPA
                  <input className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" inputMode="decimal" onChange={(event) => updateDraft(record.id, 'cgpa', event.target.value)} value={draft.cgpa} />
                </label>
                <label className="text-sm font-medium">
                  Grading scale
                  <select className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" onChange={(event) => updateDraft(record.id, 'grading_scale', event.target.value)} value={draft.grading_scale}>
                    <option value="">Select a scale</option>
                    <option value="10-point">10-point</option>
                    <option value="4-point">4-point</option>
                    <option value="percentage">Percentage</option>
                  </select>
                </label>
                <label className="text-sm font-medium">
                  Internship count
                  <input className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" inputMode="numeric" onChange={(event) => updateDraft(record.id, 'internship_count', event.target.value)} value={draft.internship_count} />
                </label>
                <label className="text-sm font-medium">
                  Skills
                  <input className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" onChange={(event) => updateDraft(record.id, 'skills', event.target.value)} placeholder="Leave blank if unavailable, or enter none" value={draft.skills} />
                </label>
                <label className="text-sm font-medium">
                  Placement status
                  <select className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" onChange={(event) => updateDraft(record.id, 'placement_status', event.target.value)} value={draft.placement_status}>
                    <option value="">Select status</option>
                    <option value="Placed">Placed</option>
                    <option value="Not Placed">Not Placed</option>
                  </select>
                </label>
                <label className="text-sm font-medium">
                  Annual salary
                  <input className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" inputMode="decimal" onChange={(event) => updateDraft(record.id, 'annual_salary', event.target.value)} value={draft.annual_salary} />
                </label>
                <label className="text-sm font-medium">
                  Annual salary unit
                  <select className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2" onChange={(event) => updateDraft(record.id, 'annual_salary_unit', event.target.value)} value={draft.annual_salary_unit}>
                    <option value="">Select unit</option>
                    <option value="INR/year">INR/year</option>
                    <option value="USD/year">USD/year</option>
                    <option value="EUR/year">EUR/year</option>
                  </select>
                </label>
                <button
                  className="inline-flex w-fit items-center gap-2 rounded-lg bg-indigo-700 px-4 py-2.5 font-medium text-white disabled:opacity-50 sm:col-span-2 lg:col-span-3"
                  disabled={savingId === record.id}
                  type="submit"
                >
                  <Save aria-hidden="true" className="h-4 w-4" />
                  <span>{savingId === record.id ? 'Saving…' : 'Save correction and revalidate'}</span>
                </button>
              </form>
            </article>
          );
        })}
      </div>
    </section>
  );
}
