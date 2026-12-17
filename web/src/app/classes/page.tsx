"use client";

import React, { useCallback, useEffect, useState } from "react";
import { DashboardShell } from "@/components/DashboardShell";
import { ApiError, apiClient } from "@/lib/api";
import type { ClassroomItem, SectionItem, StudentItem } from "@/lib/types";

export default function ClassesPage() {
  const [classes, setClasses] = useState<ClassroomItem[]>([]);
  const [sections, setSections] = useState<SectionItem[]>([]);
  const [students, setStudents] = useState<StudentItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const [newClassName, setNewClassName] = useState("");
  const [creatingClass, setCreatingClass] = useState(false);

  const [newSectionName, setNewSectionName] = useState("");
  const [newSectionClassId, setNewSectionClassId] = useState<string>("");
  const [creatingSection, setCreatingSection] = useState(false);

  // Edit Class modal
  const [editingClass, setEditingClass] = useState<ClassroomItem | null>(null);
  const [editClassName, setEditClassName] = useState("");
  const [editClassError, setEditClassError] = useState<string | null>(null);
  const [savingClass, setSavingClass] = useState(false);

  // Edit Section modal
  const [editingSection, setEditingSection] = useState<SectionItem | null>(null);
  const [editSectionName, setEditSectionName] = useState("");
  const [editSectionClassId, setEditSectionClassId] = useState<string>("");
  const [editSectionError, setEditSectionError] = useState<string | null>(null);
  const [savingSection, setSavingSection] = useState(false);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [cls, secs, stus] = await Promise.all([
        apiClient.listClasses(),
        apiClient.listSections(),
        apiClient.listStudents(),
      ]);
      setClasses(cls);
      setSections(secs);
      setStudents(stus);
      if (cls.length > 0 && !newSectionClassId) {
        setNewSectionClassId(String(cls[0].id));
      }
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load classes and sections."
      );
    } finally {
      setLoading(false);
    }
  }, [newSectionClassId]);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  async function handleCreateClass(e: React.FormEvent) {
    e.preventDefault();
    if (!newClassName.trim()) {
      return;
    }
    setCreatingClass(true);
    setError(null);
    setSuccess(null);
    try {
      await apiClient.createClass(newClassName.trim());
      setNewClassName("");
      setSuccess("Class created successfully.");
      await loadData();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to create class.");
    } finally {
      setCreatingClass(false);
    }
  }

  async function handleCreateSection(e: React.FormEvent) {
    e.preventDefault();
    if (!newSectionName.trim() || !newSectionClassId) {
      return;
    }
    setCreatingSection(true);
    setError(null);
    setSuccess(null);
    try {
      await apiClient.createSection(newSectionName.trim(), Number(newSectionClassId));
      setNewSectionName("");
      setSuccess("Section created successfully.");
      await loadData();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to create section.");
    } finally {
      setCreatingSection(false);
    }
  }

  function openEditClassModal(cls: ClassroomItem) {
    setEditingClass(cls);
    setEditClassName(cls.name);
    setEditClassError(null);
  }

  async function handleSaveClass(e: React.FormEvent) {
    e.preventDefault();
    if (!editingClass) {
      return;
    }
    if (!editClassName.trim()) {
      setEditClassError("Class name is required.");
      return;
    }
    setSavingClass(true);
    setEditClassError(null);
    setError(null);
    setSuccess(null);
    try {
      const updated = await apiClient.updateClass(
        editingClass.id,
        editClassName.trim()
      );
      setEditingClass(null);
      setSuccess(`Class "${updated.name}" updated successfully.`);
      await loadData();
    } catch (err) {
      setEditClassError(
        err instanceof ApiError ? err.message : "Failed to update class."
      );
    } finally {
      setSavingClass(false);
    }
  }

  function openEditSectionModal(sec: SectionItem) {
    setEditingSection(sec);
    setEditSectionName(sec.name);
    setEditSectionClassId(String(sec.class_id));
    setEditSectionError(null);
  }

  async function handleSaveSection(e: React.FormEvent) {
    e.preventDefault();
    if (!editingSection) {
      return;
    }
    if (!editSectionName.trim() || !editSectionClassId) {
      setEditSectionError("Section name and class are required.");
      return;
    }
    setSavingSection(true);
    setEditSectionError(null);
    setError(null);
    setSuccess(null);
    try {
      const updated = await apiClient.updateSection(
        editingSection.id,
        editSectionName.trim(),
        Number(editSectionClassId)
      );
      setEditingSection(null);
      setSuccess(`Section "${updated.name}" updated successfully.`);
      await loadData();
    } catch (err) {
      setEditSectionError(
        err instanceof ApiError ? err.message : "Failed to update section."
      );
    } finally {
      setSavingSection(false);
    }
  }

  return (
    <DashboardShell>
      <div className="space-y-6">
        <div>
          <h1 className="text-2xl font-semibold text-slate-900">
            Classes & Sections
          </h1>
          <p className="text-sm text-slate-600">
            View classes, sections, and enrolled student counts.
          </p>
        </div>

        {error && (
          <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        {success && (
          <div className="rounded-md border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
            {success}
          </div>
        )}

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <form
            onSubmit={handleCreateClass}
            className="flex items-end gap-3 rounded-lg border border-slate-200 bg-white p-4"
          >
            <div className="flex-1">
              <label className="block text-xs font-medium uppercase text-slate-500">
                New Class Name
              </label>
              <input
                type="text"
                required
                value={newClassName}
                onChange={(e) => setNewClassName(e.target.value)}
                placeholder="e.g. Grade 10"
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <button
              type="submit"
              disabled={creatingClass}
              className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {creatingClass ? "Adding..." : "Add Class"}
            </button>
          </form>

          <form
            onSubmit={handleCreateSection}
            className="flex flex-wrap items-end gap-3 rounded-lg border border-slate-200 bg-white p-4"
          >
            <div className="min-w-[140px] flex-1">
              <label className="block text-xs font-medium uppercase text-slate-500">
                Class
              </label>
              <select
                required
                value={newSectionClassId}
                onChange={(e) => setNewSectionClassId(e.target.value)}
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              >
                <option value="">Select Class</option>
                {classes.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="min-w-[140px] flex-1">
              <label className="block text-xs font-medium uppercase text-slate-500">
                New Section Name
              </label>
              <input
                type="text"
                required
                value={newSectionName}
                onChange={(e) => setNewSectionName(e.target.value)}
                placeholder="e.g. Section A"
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <button
              type="submit"
              disabled={creatingSection}
              className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {creatingSection ? "Adding..." : "Add Section"}
            </button>
          </form>
        </div>

        {loading ? (
          <p className="text-sm text-slate-500">Loading classes and sections...</p>
        ) : classes.length === 0 ? (
          <div className="rounded-lg border border-slate-200 bg-white p-6 text-center text-sm text-slate-500">
            No classes created yet.
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            {classes.map((cls) => {
              const clsSections = sections.filter((s) => s.class_id === cls.id);
              const clsStudents = students.filter((st) => st.class_id === cls.id);
              return (
                <div
                  key={cls.id}
                  className="rounded-lg border border-slate-200 bg-white p-5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="text-base font-semibold text-slate-900">
                      {cls.name}
                    </h2>
                    <div className="flex items-center gap-3">
                      <span className="text-xs font-medium text-slate-500">
                        {clsStudents.length} student(s)
                      </span>
                      <button
                        type="button"
                        onClick={() => openEditClassModal(cls)}
                        className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                      >
                        Edit
                      </button>
                    </div>
                  </div>
                  {clsSections.length === 0 ? (
                    <p className="mt-3 text-sm text-slate-500">
                      No sections in this class.
                    </p>
                  ) : (
                    <ul className="mt-3 divide-y divide-slate-100">
                      {clsSections.map((sec) => {
                        const secCount = clsStudents.filter(
                          (st) => st.section_id === sec.id
                        ).length;
                        return (
                          <li
                            key={sec.id}
                            className="flex items-center justify-between gap-2 py-2 text-sm"
                          >
                            <span className="text-slate-800">{sec.name}</span>
                            <div className="flex items-center gap-3">
                              <span className="text-xs text-slate-500">
                                {secCount} student(s)
                              </span>
                              <button
                                type="button"
                                onClick={() => openEditSectionModal(sec)}
                                className="rounded border border-slate-300 px-2 py-0.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
                              >
                                Edit
                              </button>
                            </div>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Edit Class Modal */}
      {editingClass && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h2 className="text-lg font-semibold text-slate-900">Edit Class</h2>
            <form onSubmit={handleSaveClass} className="mt-4 space-y-4">
              {editClassError && (
                <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                  {editClassError}
                </div>
              )}
              <div>
                <label className="block text-xs font-medium text-slate-700">
                  Class Name
                </label>
                <input
                  type="text"
                  required
                  value={editClassName}
                  onChange={(e) => setEditClassName(e.target.value)}
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                />
              </div>
              <div className="flex justify-end gap-3 pt-2">
                <button
                  type="button"
                  onClick={() => setEditingClass(null)}
                  className="rounded-md border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={savingClass}
                  className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  {savingClass ? "Saving..." : "Save"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Edit Section Modal */}
      {editingSection && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h2 className="text-lg font-semibold text-slate-900">
              Edit Section
            </h2>
            <form onSubmit={handleSaveSection} className="mt-4 space-y-4">
              {editSectionError && (
                <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
                  {editSectionError}
                </div>
              )}
              <div>
                <label className="block text-xs font-medium text-slate-700">
                  Class
                </label>
                <select
                  required
                  value={editSectionClassId}
                  onChange={(e) => setEditSectionClassId(e.target.value)}
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                >
                  {classes.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="block text-xs font-medium text-slate-700">
                  Section Name
                </label>
                <input
                  type="text"
                  required
                  value={editSectionName}
                  onChange={(e) => setEditSectionName(e.target.value)}
                  className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                />
              </div>
              <div className="flex justify-end gap-3 pt-2">
                <button
                  type="button"
                  onClick={() => setEditingSection(null)}
                  className="rounded-md border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={savingSection}
                  className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  {savingSection ? "Saving..." : "Save"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </DashboardShell>
  );
}
