// src/client.ts — GraphQL-first Canvas client, verified against fhict.instructure.com schema

import {
  CanvasCourse,
  CanvasAssignment,
  CanvasSubmission,
  CanvasUser,
  CanvasEnrollment,
  CreateCourseArgs,
  UpdateCourseArgs,
  CreateAssignmentArgs,
  UpdateAssignmentArgs,
  SubmitGradeArgs,
  EnrollUserArgs,
  CanvasAPIError,
  CanvasDiscussionTopic,
  CanvasModule,
  CanvasModuleItem,
  CanvasQuiz,
  CanvasAnnouncement,
  CanvasUserProfile,
  CanvasScope,
  CanvasAssignmentSubmission,
  CanvasPage,
  CanvasCalendarEvent,
  CanvasRubric,
  CanvasAssignmentGroup,
  CanvasConversation,
  CanvasNotification,
  CanvasFile,
  CanvasSyllabus,
  CanvasDashboard,
  SubmitAssignmentArgs,
  FileUploadArgs,
  CanvasAccount,
  CreateUserArgs,
  CanvasAccountReport,
  CreateReportArgs,
  ListAccountCoursesArgs,
  ListAccountUsersArgs
} from './types.js';

interface GQLResponse<T> {
  data?: T;
  errors?: Array<{ message: string; locations?: unknown; path?: string[] }>;
}

// Map GQL __typename from ModuleItemInterface to CanvasModuleItemType
const ITEM_TYPE_MAP: Record<string, string> = {
  Assignment: 'Assignment', Discussion: 'Discussion', Page: 'Page',
  Quiz: 'Quiz', File: 'File', ExternalTool: 'ExternalTool',
  ExternalUrl: 'ExternalUrl', SubHeader: 'SubHeader'
};

export class CanvasClient {
  private readonly gqlEndpoint: string;
  private readonly restBase: string;
  private readonly headers: Record<string, string>;
  private readonly maxRetries: number;
  private readonly retryDelay: number;

  constructor(token: string, domain: string, options?: { maxRetries?: number; retryDelay?: number }) {
    this.gqlEndpoint = `https://${domain}/api/graphql`;
    this.restBase = `https://${domain}/api/v1`;
    this.maxRetries = options?.maxRetries ?? 3;
    this.retryDelay = options?.retryDelay ?? 1000;
    this.headers = {
      Authorization: `Bearer ${token}`,
      'Content-Type': 'application/json'
    };
  }

  // ─── Core transport ───────────────────────────────────────────────────────

  private sleep(ms: number) { return new Promise<void>(r => setTimeout(r, ms)); }

  private isRetryable(err: unknown): boolean {
    if (err instanceof CanvasAPIError) return err.statusCode === 429 || (err.statusCode ?? 0) >= 500;
    const msg = err instanceof Error ? err.message.toLowerCase() : '';
    return msg.includes('timeout') || msg.includes('rate limit');
  }

  private async withRetry<T>(fn: () => Promise<T>, attempt = 0): Promise<T> {
    try {
      return await fn();
    } catch (err) {
      if (attempt < this.maxRetries && this.isRetryable(err)) {
        const delay = this.retryDelay * Math.pow(2, attempt);
        console.error(`[Canvas] retry ${attempt + 1}/${this.maxRetries} in ${delay}ms`);
        await this.sleep(delay);
        return this.withRetry(fn, attempt + 1);
      }
      throw err;
    }
  }

  // Public so index.ts can expose canvas_graphql tool
  async gql<T>(document: string, variables?: Record<string, unknown>): Promise<T> {
    return this.withRetry(async () => {
      console.error(`[Canvas GQL] ${document.trim().split('\n')[0]}`);
      const res = await fetch(this.gqlEndpoint, {
        method: 'POST',
        headers: this.headers,
        body: JSON.stringify({ query: document, variables }),
        signal: AbortSignal.timeout(30_000)
      });

      if (!res.ok) {
        const text = await res.text().catch(() => '');
        throw new CanvasAPIError(`Canvas GraphQL HTTP ${res.status}: ${text.slice(0, 200)}`, res.status, text);
      }

      const json = (await res.json()) as GQLResponse<T>;
      if (json.errors?.length) {
        throw new CanvasAPIError(
          `Canvas GraphQL error: ${json.errors.map(e => e.message).join('; ')}`,
          200,
          json.errors
        );
      }
      if (json.data === undefined) throw new CanvasAPIError('Canvas GraphQL returned no data', 200, json);
      return json.data;
    });
  }

  // ─── REST helpers ─────────────────────────────────────────────────────────

  private async restFetch<T>(method: string, path: string, body?: unknown, params?: Record<string, unknown>): Promise<T> {
    return this.withRetry(async () => {
      const url = new URL(`${this.restBase}${path}`);
      if (params) {
        for (const [k, v] of Object.entries(params)) {
          if (v == null) continue;
          if (Array.isArray(v)) v.forEach(i => url.searchParams.append(`${k}[]`, String(i)));
          else url.searchParams.set(k, String(v));
        }
      }

      console.error(`[Canvas REST] ${method} ${path}`);
      const res = await fetch(url.toString(), {
        method,
        headers: this.headers,
        body: body != null ? JSON.stringify(body) : undefined,
        signal: AbortSignal.timeout(30_000)
      });

      if (!res.ok) {
        const text = await res.text().catch(() => '');
        throw new CanvasAPIError(`Canvas REST ${res.status}: ${text.slice(0, 200)}`, res.status, text);
      }

      if (res.status === 204 || res.headers.get('content-length') === '0') return undefined as unknown as T;

      const data = (await res.json()) as T;
      if (Array.isArray(data)) {
        const next = this.nextLink(res.headers.get('link') ?? '');
        if (next) {
          const more = await this.restFollowPages<unknown[]>(next);
          return [...(data as unknown[]), ...more] as unknown as T;
        }
      }
      return data;
    });
  }

  private async restFollowPages<T extends unknown[]>(url: string): Promise<T> {
    const res = await fetch(url, { headers: this.headers, signal: AbortSignal.timeout(30_000) });
    if (!res.ok) {
      const text = await res.text().catch(() => '');
      throw new CanvasAPIError(`Canvas REST ${res.status}: ${text.slice(0, 200)}`, res.status, text);
    }
    const data = (await res.json()) as T;
    const next = this.nextLink(res.headers.get('link') ?? '');
    if (next && Array.isArray(data)) {
      const more = await this.restFollowPages<unknown[]>(next);
      return [...data, ...more] as unknown as T;
    }
    return data;
  }

  private nextLink(header: string): string | null {
    for (const part of header.split(',')) {
      if (part.includes('rel="next"')) {
        const m = part.match(/<(.+?)>/);
        return m ? m[1] : null;
      }
    }
    return null;
  }

  private restGet<T>(path: string, params?: Record<string, unknown>) {
    return this.restFetch<T>('GET', path, undefined, params);
  }
  private restPost<T>(path: string, body?: unknown)  { return this.restFetch<T>('POST', path, body); }
  private restPut<T>(path: string, body?: unknown)   { return this.restFetch<T>('PUT',  path, body); }
  private restDelete(path: string)                   { return this.restFetch<void>('DELETE', path); }

  // ─── Node mappers ─────────────────────────────────────────────────────────

  private mapCourse(n: any): CanvasCourse {
    return {
      id: Number(n._id),
      name: n.name,
      course_code: n.courseCode ?? '',
      workflow_state: n.state ?? 'available',
      // Course GQL has account: { _id } not accountId; startAt/endAt live on term
      account_id: Number(n.account?._id ?? 0),
      start_at: n.term?.startAt ?? null,
      end_at: n.term?.endAt ?? null,
      syllabus_body: n.syllabusBody,
      term: n.term ? { id: Number(n.term._id), name: n.term.name, start_at: n.term.startAt ?? null, end_at: n.term.endAt ?? null } : undefined,
      total_students: n.usersConnectionCount ?? n.total_students
    } as CanvasCourse;
  }

  private mapAssignment(n: any, courseId?: number): CanvasAssignment {
    return {
      id: Number(n._id),
      course_id: courseId ?? Number(n.courseId ?? 0),
      name: n.name ?? n.title ?? '',
      description: n.description ?? '',
      due_at: n.dueAt ?? null,
      lock_at: n.lockAt ?? null,
      unlock_at: n.unlockAt ?? null,
      points_possible: n.pointsPossible ?? 0,
      position: n.position ?? 0,
      submission_types: n.submissionTypes ?? [],
      assignment_group_id: Number(n.assignmentGroup?._id ?? 0),
      assignment_group: n.assignmentGroup ? {
        id: Number(n.assignmentGroup._id), name: n.assignmentGroup.name,
        position: 0, weight: n.assignmentGroup.groupWeight ?? 0, group_weight: n.assignmentGroup.groupWeight ?? 0
      } : undefined,
      html_url: n.htmlUrl ?? '',
      published: n.published ?? false,
      grading_type: n.gradingType ?? 'points'
    } as CanvasAssignment;
  }

  private mapEnrollment(n: any, courseId?: number): CanvasEnrollment {
    return {
      id: Number(n._id ?? 0),
      user_id: Number(n.user?._id ?? n.userId ?? 0),
      course_id: courseId ?? Number(n.course?._id ?? 0),
      type: n.type ?? 'StudentEnrollment',
      role: n.type ?? 'StudentEnrollment',
      enrollment_state: n.enrollmentState ?? n.state ?? 'active',
      grades: n.grades ? {
        current_score: n.grades.currentScore ?? null,
        final_score: n.grades.finalScore ?? null,
        current_grade: n.grades.currentGrade ?? null,
        final_grade: n.grades.finalGrade ?? null,
        override_score: n.grades.overrideScore ?? null,
        override_grade: n.grades.overrideGrade ?? null
      } : undefined,
      user: n.user ? {
        id: Number(n.user._id), name: n.user.name ?? '',
        sortable_name: n.user.sortableName ?? '', short_name: n.user.shortName ?? '',
        sis_user_id: null, email: n.user.email ?? '', avatar_url: n.user.avatarUrl ?? ''
      } : undefined
    } as CanvasEnrollment;
  }

  private mapModule(n: any): CanvasModule {
    // Module.progression.workflowState gives the user's progress state (locked/unlocked/started/completed)
    const state = n.progression?.workflowState ?? (n.published ? 'unlocked' : 'locked');
    return {
      id: Number(n._id),
      name: n.name ?? '',
      position: n.position ?? 0,
      unlock_at: n.unlockAt ?? null,
      require_sequential_progress: n.requireSequentialProgress ?? false,
      prerequisite_module_ids: [], // ModulePrerequisite has no _id in GQL
      state: state as any,
      completed_at: n.progression?.completedAt ?? null,
      items_count: n.moduleItems?.length ?? 0,
      items_url: '',
      items: (n.moduleItems ?? []).map((i: any) => this.mapModuleItem(i))
    };
  }

  private mapModuleItem(i: any): CanvasModuleItem {
    const typename = i.content?.__typename ?? '';
    return {
      id: Number(i._id),
      title: i.title ?? '',
      type: (ITEM_TYPE_MAP[typename] ?? 'SubHeader') as any,
      module_id: Number(i.module?._id ?? 0),
      position: i.position ?? 0,
      indent: i.indent ?? 0,
      html_url: i.moduleItemUrl ?? i.url ?? '',
      url: i.url ?? undefined,
      published: i.published ?? false
    };
  }

  // ─── Health check ─────────────────────────────────────────────────────────

  async healthCheck(): Promise<{ status: 'ok' | 'error'; timestamp: string; user?: any }> {
    try {
      const user = await this.getUserProfile();
      return { status: 'ok', timestamp: new Date().toISOString(), user: { id: user.id, name: user.name } };
    } catch {
      return { status: 'error', timestamp: new Date().toISOString() };
    }
  }

  // ─── Courses ──────────────────────────────────────────────────────────────

  async listCourses(includeEnded = false): Promise<CanvasCourse[]> {
    const data = await this.gql<{ allCourses: any[] }>(`
      query ListCourses {
        allCourses {
          _id name courseCode state
          account { _id }
          term { _id name startAt endAt }
        }
      }
    `);
    let courses = (data.allCourses ?? []).map(n => this.mapCourse(n));
    if (!includeEnded) courses = courses.filter(c => c.workflow_state === 'available' || c.workflow_state === 'completed');
    return courses;
  }

  async getCourse(courseId: number): Promise<CanvasCourse> {
    const data = await this.gql<{ course: any }>(`
      query GetCourse($id: ID!) {
        course(id: $id) {
          _id name courseCode state syllabusBody
          account { _id }
          term { _id name startAt endAt }
          usersConnectionCount
        }
      }
    `, { id: String(courseId) });
    if (!data.course) throw new CanvasAPIError(`Course ${courseId} not found`, 404);
    return this.mapCourse(data.course);
  }

  async createCourse(args: CreateCourseArgs): Promise<CanvasCourse> {
    const { account_id, ...courseData } = args;
    return this.restPost<CanvasCourse>(`/accounts/${account_id}/courses`, { course: courseData });
  }

  async updateCourse(args: UpdateCourseArgs): Promise<CanvasCourse> {
    const { course_id, ...rest } = args;
    return this.restPut<CanvasCourse>(`/courses/${course_id}`, { course: rest });
  }

  async deleteCourse(courseId: number): Promise<void> {
    await this.restDelete(`/courses/${courseId}`);
  }

  // ─── Assignments ──────────────────────────────────────────────────────────

  async listAssignments(courseId: number, includeSubmissions = false): Promise<CanvasAssignment[]> {
    const submFrag = includeSubmissions ? `
      submissionsConnection {
        nodes { _id submittedAt score grade attempt state late missing }
      }` : '';

    const data = await this.gql<{ course: { assignmentsConnection: { nodes: any[] } } }>(`
      query ListAssignments($courseId: ID!) {
        course(id: $courseId) {
          assignmentsConnection {
            nodes {
              _id name description dueAt lockAt unlockAt pointsPossible position
              submissionTypes htmlUrl published gradingType
              assignmentGroup { _id name groupWeight }
              ${submFrag}
            }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.assignmentsConnection?.nodes ?? []).map(n => this.mapAssignment(n, courseId));
  }

  async getAssignment(courseId: number, assignmentId: number, includeSubmission = false): Promise<CanvasAssignment> {
    const submFrag = includeSubmission ? `
      submissionsConnection {
        nodes { _id submittedAt score grade attempt state late missing
          commentsConnection { nodes { _id comment createdAt author { _id name } } }
        }
      }` : '';

    const data = await this.gql<{ course: { assignment: any } }>(`
      query GetAssignment($courseId: ID!, $id: ID!) {
        course(id: $courseId) {
          assignment(id: $id) {
            _id name description dueAt lockAt unlockAt pointsPossible position
            submissionTypes htmlUrl published gradingType
            assignmentGroup { _id name groupWeight }
            ${submFrag}
          }
        }
      }
    `, { courseId: String(courseId), id: String(assignmentId) });
    if (!data.course?.assignment) throw new CanvasAPIError(`Assignment ${assignmentId} not found`, 404);
    return this.mapAssignment(data.course.assignment, courseId);
  }

  async createAssignment(args: CreateAssignmentArgs): Promise<CanvasAssignment> {
    const { course_id, ...rest } = args;
    const data = await this.gql<{ createAssignment: { assignment: any; errors: any[] } }>(`
      mutation CreateAssignment($input: CreateAssignmentInput!) {
        createAssignment(input: $input) {
          assignment {
            _id name description dueAt lockAt unlockAt pointsPossible position
            submissionTypes htmlUrl published gradingType
            assignmentGroup { _id name groupWeight }
          }
          errors { attribute message }
        }
      }
    `, {
      input: {
        courseId: String(course_id), name: rest.name, description: rest.description,
        dueAt: rest.due_at, lockAt: rest.lock_at, unlockAt: rest.unlock_at,
        pointsPossible: rest.points_possible, gradingType: rest.grading_type,
        submissionTypes: rest.submission_types, published: rest.published
      }
    });
    if (data.createAssignment.errors?.length) {
      throw new CanvasAPIError(`createAssignment: ${data.createAssignment.errors.map((e: any) => `${e.attribute}: ${e.message}`).join('; ')}`);
    }
    return this.mapAssignment(data.createAssignment.assignment, course_id);
  }

  async updateAssignment(args: UpdateAssignmentArgs): Promise<CanvasAssignment> {
    const { course_id, assignment_id, ...rest } = args;
    const data = await this.gql<{ updateAssignment: { assignment: any; errors: any[] } }>(`
      mutation UpdateAssignment($input: UpdateAssignmentInput!) {
        updateAssignment(input: $input) {
          assignment {
            _id name description dueAt lockAt unlockAt pointsPossible position
            submissionTypes htmlUrl published gradingType
            assignmentGroup { _id name groupWeight }
          }
          errors { attribute message }
        }
      }
    `, {
      input: {
        id: String(assignment_id), name: rest.name, description: rest.description,
        dueAt: rest.due_at, lockAt: rest.lock_at, unlockAt: rest.unlock_at,
        pointsPossible: rest.points_possible, gradingType: rest.grading_type,
        submissionTypes: rest.submission_types, published: rest.published
      }
    });
    if (data.updateAssignment.errors?.length) {
      throw new CanvasAPIError(`updateAssignment: ${data.updateAssignment.errors.map((e: any) => `${e.attribute}: ${e.message}`).join('; ')}`);
    }
    return this.mapAssignment(data.updateAssignment.assignment, course_id);
  }

  async deleteAssignment(_courseId: number, assignmentId: number): Promise<void> {
    await this.gql(`
      mutation DeleteAssignment($id: ID!) {
        deleteAssignment(input: { id: $id }) {
          assignment { _id }
          errors { attribute message }
        }
      }
    `, { id: String(assignmentId) });
  }

  // ─── Assignment groups ────────────────────────────────────────────────────

  async listAssignmentGroups(courseId: number): Promise<CanvasAssignmentGroup[]> {
    const data = await this.gql<{ course: { assignmentGroupsConnection: { nodes: any[] } } }>(`
      query ListAssignmentGroups($courseId: ID!) {
        course(id: $courseId) {
          assignmentGroupsConnection {
            nodes {
              _id name position groupWeight
              assignmentsConnection {
                nodes { _id name dueAt pointsPossible published submissionTypes }
              }
            }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.assignmentGroupsConnection?.nodes ?? []).map((n: any) => ({
      id: Number(n._id), name: n.name, position: n.position ?? 0,
      weight: n.groupWeight ?? 0, group_weight: n.groupWeight ?? 0,
      assignments: (n.assignmentsConnection?.nodes ?? []).map((a: any) => this.mapAssignment(a, courseId))
    }));
  }

  async getAssignmentGroup(courseId: number, groupId: number): Promise<CanvasAssignmentGroup> {
    return this.restGet<CanvasAssignmentGroup>(`/courses/${courseId}/assignment_groups/${groupId}`, { include: ['assignments'] });
  }

  // ─── Submissions ──────────────────────────────────────────────────────────

  async getSubmissions(courseId: number, assignmentId: number): Promise<CanvasSubmission[]> {
    const data = await this.gql<{ course: { assignment: { submissionsConnection: { nodes: any[] } } } }>(`
      query GetSubmissions($courseId: ID!, $assignmentId: ID!) {
        course(id: $courseId) {
          assignment(id: $assignmentId) {
            submissionsConnection {
              nodes {
                _id userId assignmentId submittedAt score grade attempt state
                body url late missing
                commentsConnection {
                  nodes { _id comment createdAt author { _id name } }
                }
              }
            }
          }
        }
      }
    `, { courseId: String(courseId), assignmentId: String(assignmentId) });

    return (data.course?.assignment?.submissionsConnection?.nodes ?? []).map((n: any) => ({
      id: Number(n._id), assignment_id: Number(n.assignmentId ?? assignmentId),
      user_id: Number(n.userId ?? 0), submitted_at: n.submittedAt ?? null,
      score: n.score ?? null, grade: n.grade ?? null, attempt: n.attempt ?? 0,
      workflow_state: n.state ?? 'unsubmitted', body: n.body, url: n.url,
      late: n.late ?? false, missing: n.missing ?? false,
      submission_comments: (n.commentsConnection?.nodes ?? []).map((c: any) => ({
        id: Number(c._id ?? 0), comment: c.comment ?? '', created_at: c.createdAt ?? '',
        author_id: Number(c.author?._id ?? 0), author_name: c.author?.name ?? ''
      }))
    } as CanvasSubmission));
  }

  async getSubmission(courseId: number, assignmentId: number, userId: number | 'self' = 'self'): Promise<CanvasSubmission> {
    return this.restGet<CanvasSubmission>(
      `/courses/${courseId}/assignments/${assignmentId}/submissions/${userId}`,
      { include: ['submission_comments', 'rubric_assessment'] }
    );
  }

  async submitGrade(args: SubmitGradeArgs): Promise<CanvasSubmission> {
    const { course_id, assignment_id, user_id, grade, comment } = args;
    return this.restPut<CanvasSubmission>(
      `/courses/${course_id}/assignments/${assignment_id}/submissions/${user_id}`,
      { submission: { posted_grade: grade }, comment: comment ? { text_comment: comment } : undefined }
    );
  }

  async submitAssignment(args: SubmitAssignmentArgs): Promise<CanvasAssignmentSubmission> {
    const { course_id, assignment_id, submission_type, body, url, file_ids } = args;
    const sub: any = { submission_type };
    if (body) sub.body = body;
    if (url) sub.url = url;
    if (file_ids?.length) sub.file_ids = file_ids;
    return this.restPost<CanvasAssignmentSubmission>(
      `/courses/${course_id}/assignments/${assignment_id}/submissions`,
      { submission: sub }
    );
  }

  // ─── Files (REST) ─────────────────────────────────────────────────────────

  async listFiles(courseId: number, folderId?: number): Promise<CanvasFile[]> {
    return this.restGet<CanvasFile[]>(folderId ? `/folders/${folderId}/files` : `/courses/${courseId}/files`);
  }

  async getFile(fileId: number): Promise<CanvasFile> {
    return this.restGet<CanvasFile>(`/files/${fileId}`);
  }

  async uploadFile(args: FileUploadArgs): Promise<CanvasFile> {
    const ep = args.folder_id ? `/folders/${args.folder_id}/files` : `/courses/${args.course_id}/files`;
    return this.restPost<CanvasFile>(ep, { name: args.name, size: args.size, content_type: args.content_type ?? 'application/octet-stream' });
  }

  async listFolders(courseId: number): Promise<any[]> {
    return this.restGet<any[]>(`/courses/${courseId}/folders`);
  }

  // ─── Pages (REST — GQL Page type has no body/htmlUrl) ────────────────────

  async listPages(courseId: number): Promise<CanvasPage[]> {
    return this.restGet<CanvasPage[]>(`/courses/${courseId}/pages`);
  }

  async getPage(courseId: number, pageUrl: string): Promise<CanvasPage> {
    return this.restGet<CanvasPage>(`/courses/${courseId}/pages/${pageUrl}`);
  }

  // ─── Calendar events (REST) ───────────────────────────────────────────────

  async listCalendarEvents(startDate?: string, endDate?: string): Promise<CanvasCalendarEvent[]> {
    const p: any = { type: 'event', all_events: true };
    if (startDate) p.start_date = startDate;
    if (endDate) p.end_date = endDate;
    return this.restGet<CanvasCalendarEvent[]>('/calendar_events', p);
  }

  async getUpcomingAssignments(limit = 10): Promise<CanvasAssignment[]> {
    const events = await this.restGet<any[]>('/users/self/upcoming_events', { limit });
    return events.filter((e: any) => e.assignment);
  }

  // ─── Rubrics (REST) ───────────────────────────────────────────────────────

  async listRubrics(courseId: number): Promise<CanvasRubric[]> {
    return this.restGet<CanvasRubric[]>(`/courses/${courseId}/rubrics`);
  }

  async getRubric(courseId: number, rubricId: number): Promise<CanvasRubric> {
    return this.restGet<CanvasRubric>(`/courses/${courseId}/rubrics/${rubricId}`);
  }

  // ─── Dashboard (REST) ─────────────────────────────────────────────────────

  async getDashboard(): Promise<CanvasDashboard> {
    return this.restGet<CanvasDashboard>('/users/self/dashboard');
  }

  async getDashboardCards(): Promise<any[]> {
    return this.restGet<any[]>('/dashboard/dashboard_cards');
  }

  // ─── Syllabus ─────────────────────────────────────────────────────────────

  async getSyllabus(courseId: number): Promise<CanvasSyllabus> {
    const data = await this.gql<{ course: { syllabusBody: string } }>(`
      query GetSyllabus($courseId: ID!) {
        course(id: $courseId) { syllabusBody }
      }
    `, { courseId: String(courseId) });
    return { course_id: courseId, syllabus_body: data.course?.syllabusBody ?? '' };
  }

  // ─── Conversations (REST) ─────────────────────────────────────────────────

  async listConversations(): Promise<CanvasConversation[]> {
    return this.restGet<CanvasConversation[]>('/conversations');
  }

  async getConversation(conversationId: number): Promise<CanvasConversation> {
    return this.restGet<CanvasConversation>(`/conversations/${conversationId}`);
  }

  async createConversation(recipients: string[], body: string, subject?: string): Promise<CanvasConversation> {
    return this.restPost<CanvasConversation>('/conversations', { recipients, body, subject });
  }

  // ─── Notifications (REST) ─────────────────────────────────────────────────

  async listNotifications(): Promise<CanvasNotification[]> {
    return this.restGet<CanvasNotification[]>('/users/self/activity_stream');
  }

  // ─── Users & enrollments ──────────────────────────────────────────────────

  async listUsers(courseId: number): Promise<CanvasUser[]> {
    const data = await this.gql<{ course: { usersConnection: { nodes: any[] } } }>(`
      query ListUsers($courseId: ID!) {
        course(id: $courseId) {
          usersConnection {
            nodes { _id name sortableName shortName email avatarUrl loginId }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.usersConnection?.nodes ?? []).map((n: any) => ({
      id: Number(n._id), name: n.name, sortable_name: n.sortableName ?? '',
      short_name: n.shortName ?? '', sis_user_id: null,
      email: n.email ?? '', avatar_url: n.avatarUrl ?? '', login_id: n.loginId
    } as CanvasUser));
  }

  async getEnrollments(courseId: number): Promise<CanvasEnrollment[]> {
    const data = await this.gql<{ course: { enrollmentsConnection: { nodes: any[] } } }>(`
      query GetEnrollments($courseId: ID!) {
        course(id: $courseId) {
          enrollmentsConnection {
            nodes {
              _id type state enrollmentState
              user { _id name sortableName email avatarUrl }
              grades { currentScore finalScore currentGrade finalGrade }
            }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.enrollmentsConnection?.nodes ?? []).map(n => this.mapEnrollment(n, courseId));
  }

  async enrollUser(args: EnrollUserArgs): Promise<CanvasEnrollment> {
    return this.restPost<CanvasEnrollment>(`/courses/${args.course_id}/enrollments`, {
      enrollment: { user_id: args.user_id, type: args.role ?? 'StudentEnrollment', enrollment_state: args.enrollment_state ?? 'active' }
    });
  }

  async unenrollUser(courseId: number, enrollmentId: number): Promise<void> {
    await this.restDelete(`/courses/${courseId}/enrollments/${enrollmentId}`);
  }

  // ─── Grades ───────────────────────────────────────────────────────────────

  async getCourseGrades(courseId: number): Promise<CanvasEnrollment[]> {
    const data = await this.gql<{ course: { enrollmentsConnection: { nodes: any[] } } }>(`
      query GetCourseGrades($courseId: ID!) {
        course(id: $courseId) {
          enrollmentsConnection {
            nodes {
              _id type state enrollmentState
              user { _id name }
              grades { currentScore finalScore currentGrade finalGrade overrideScore overrideGrade }
            }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.enrollmentsConnection?.nodes ?? []).map(n => this.mapEnrollment(n, courseId));
  }

  // getUserGrades: no currentUser in GQL → use REST
  async getUserGrades(): Promise<any> {
    return this.restGet<any>('/users/self/grades');
  }

  // ─── User profile (REST — no currentUser in GQL on this Canvas version) ──

  async getUserProfile(): Promise<CanvasUserProfile> {
    return this.restGet<CanvasUserProfile>('/users/self/profile');
  }

  async updateUserProfile(profileData: Partial<CanvasUserProfile>): Promise<CanvasUserProfile> {
    return this.restPut<CanvasUserProfile>('/users/self', { user: profileData });
  }

  // ─── Student courses ──────────────────────────────────────────────────────

  async listStudentCourses(): Promise<CanvasCourse[]> {
    // allCourses already returns courses the user has access to
    return this.listCourses(false);
  }

  // ─── Modules ──────────────────────────────────────────────────────────────

  async listModules(courseId: number): Promise<CanvasModule[]> {
    const data = await this.gql<{ course: { modulesConnection: { nodes: any[] } } }>(`
      query ListModules($courseId: ID!) {
        course(id: $courseId) {
          modulesConnection {
            nodes {
              _id name position published requireSequentialProgress unlockAt
              progression { workflowState completedAt }
              prerequisites { name type }
              moduleItems {
                _id title position indent url moduleItemUrl published
                content {
                  __typename
                  ... on Assignment { _id }
                  ... on Discussion { _id }
                  ... on Page { _id }
                  ... on Quiz { _id }
                  ... on File { _id }
                }
              }
            }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.modulesConnection?.nodes ?? []).map(n => this.mapModule(n));
  }

  async getModule(courseId: number, moduleId: number): Promise<CanvasModule> {
    const modules = await this.listModules(courseId);
    const mod = modules.find(m => m.id === moduleId);
    if (!mod) throw new CanvasAPIError(`Module ${moduleId} not found`, 404);
    return mod;
  }

  async listModuleItems(courseId: number, moduleId: number): Promise<CanvasModuleItem[]> {
    const mod = await this.getModule(courseId, moduleId);
    return mod.items ?? [];
  }

  async getModuleItem(courseId: number, moduleId: number, itemId: number): Promise<CanvasModuleItem> {
    const items = await this.listModuleItems(courseId, moduleId);
    const item = items.find(i => i.id === itemId);
    if (!item) throw new CanvasAPIError(`Module item ${itemId} not found`, 404);
    return item;
  }

  async markModuleItemComplete(courseId: number, moduleId: number, itemId: number): Promise<void> {
    await this.restPut(`/courses/${courseId}/modules/${moduleId}/items/${itemId}/done`);
  }

  // ─── Discussions ──────────────────────────────────────────────────────────

  async listDiscussionTopics(courseId: number): Promise<CanvasDiscussionTopic[]> {
    const data = await this.gql<{ course: { discussionsConnection: { nodes: any[] } } }>(`
      query ListDiscussions($courseId: ID!) {
        course(id: $courseId) {
          discussionsConnection(filter: { isAnnouncement: false }) {
            nodes {
              _id title message postedAt requireInitialPost userCount
              isAnnouncement assignment { _id name }
            }
          }
        }
      }
    `, { courseId: String(courseId) });
    return (data.course?.discussionsConnection?.nodes ?? []).map((n: any) => ({
      id: Number(n._id), title: n.title ?? '', message: n.message ?? '',
      html_url: '', posted_at: n.postedAt ?? '',
      assignment_id: n.assignment ? Number(n.assignment._id) : null,
      discussion_type: 'side_comment', require_initial_post: n.requireInitialPost ?? false,
      user_has_posted: false, discussion_subentry_count: 0,
      read_state: 'unread' as const, unread_count: 0
    } as CanvasDiscussionTopic));
  }

  async getDiscussionTopic(courseId: number, topicId: number): Promise<CanvasDiscussionTopic> {
    const topics = await this.listDiscussionTopics(courseId);
    const topic = topics.find(t => t.id === topicId);
    if (!topic) throw new CanvasAPIError(`Discussion topic ${topicId} not found`, 404);
    return topic;
  }

  async postToDiscussion(_courseId: number, topicId: number, message: string): Promise<any> {
    const data = await this.gql<{ createDiscussionEntry: { discussionEntry: any; errors: any[] } }>(`
      mutation PostDiscussion($topicId: ID!, $message: String!) {
        createDiscussionEntry(input: { discussionTopicId: $topicId, message: $message }) {
          discussionEntry { _id message createdAt }
          errors { attribute message }
        }
      }
    `, { topicId: String(topicId), message });
    if (data.createDiscussionEntry.errors?.length) {
      throw new CanvasAPIError(`postToDiscussion: ${data.createDiscussionEntry.errors.map((e: any) => e.message).join('; ')}`);
    }
    return data.createDiscussionEntry.discussionEntry;
  }

  // ─── Announcements ────────────────────────────────────────────────────────

  async listAnnouncements(courseId: string): Promise<CanvasAnnouncement[]> {
    const data = await this.gql<{ course: { discussionsConnection: { nodes: any[] } } }>(`
      query ListAnnouncements($courseId: ID!) {
        course(id: $courseId) {
          discussionsConnection(filter: { isAnnouncement: true }) {
            nodes { _id title message postedAt }
          }
        }
      }
    `, { courseId });
    return (data.course?.discussionsConnection?.nodes ?? []).map((n: any) => ({
      id: Number(n._id), title: n.title ?? '', message: n.message ?? '',
      posted_at: n.postedAt ?? '', html_url: '',
      user_has_posted: false, discussion_subentry_count: 0
    } as CanvasAnnouncement));
  }

  // ─── Quizzes (REST) ───────────────────────────────────────────────────────

  async listQuizzes(courseId: string): Promise<CanvasQuiz[]> {
    return this.restGet<CanvasQuiz[]>(`/courses/${courseId}/quizzes`);
  }

  async getQuiz(courseId: string, quizId: number): Promise<CanvasQuiz> {
    return this.restGet<CanvasQuiz>(`/courses/${courseId}/quizzes/${quizId}`);
  }

  async createQuiz(courseId: number, quizData: Partial<CanvasQuiz>): Promise<CanvasQuiz> {
    return this.restPost<CanvasQuiz>(`/courses/${courseId}/quizzes`, { quiz: quizData });
  }

  async updateQuiz(courseId: number, quizId: number, quizData: Partial<CanvasQuiz>): Promise<CanvasQuiz> {
    return this.restPut<CanvasQuiz>(`/courses/${courseId}/quizzes/${quizId}`, { quiz: quizData });
  }

  async deleteQuiz(courseId: number, quizId: number): Promise<void> {
    await this.restDelete(`/courses/${courseId}/quizzes/${quizId}`);
  }

  async startQuizAttempt(courseId: number, quizId: number): Promise<any> {
    return this.restPost<any>(`/courses/${courseId}/quizzes/${quizId}/submissions`);
  }

  async submitQuizAttempt(courseId: number, quizId: number, submissionId: number, answers: any): Promise<any> {
    return this.restPost<any>(
      `/courses/${courseId}/quizzes/${quizId}/submissions/${submissionId}/complete`,
      { quiz_submissions: [{ attempt: 1, questions: answers }] }
    );
  }

  // ─── Token scopes (REST) ──────────────────────────────────────────────────

  async listTokenScopes(accountId: number, groupBy?: string): Promise<CanvasScope[]> {
    const p: Record<string, string> = {};
    if (groupBy) p.group_by = groupBy;
    return this.restGet<CanvasScope[]>(`/accounts/${accountId}/scopes`, p);
  }

  // ─── Account management (REST) ────────────────────────────────────────────

  async getAccount(accountId: number): Promise<CanvasAccount> {
    return this.restGet<CanvasAccount>(`/accounts/${accountId}`);
  }

  async listAccountCourses(args: ListAccountCoursesArgs): Promise<CanvasCourse[]> {
    const { account_id, ...params } = args;
    return this.restGet<CanvasCourse[]>(`/accounts/${account_id}/courses`, params as any);
  }

  async listAccountUsers(args: ListAccountUsersArgs): Promise<CanvasUser[]> {
    const { account_id, ...params } = args;
    return this.restGet<CanvasUser[]>(`/accounts/${account_id}/users`, params as any);
  }

  async createUser(args: CreateUserArgs): Promise<CanvasUser> {
    const { account_id, ...userData } = args;
    return this.restPost<CanvasUser>(`/accounts/${account_id}/users`, userData);
  }

  async listSubAccounts(accountId: number): Promise<CanvasAccount[]> {
    return this.restGet<CanvasAccount[]>(`/accounts/${accountId}/sub_accounts`);
  }

  async getAccountReports(accountId: number): Promise<any[]> {
    return this.restGet<any[]>(`/accounts/${accountId}/reports`);
  }

  async createAccountReport(args: CreateReportArgs): Promise<CanvasAccountReport> {
    const { account_id, report, parameters } = args;
    return this.restPost<CanvasAccountReport>(`/accounts/${account_id}/reports/${report}`, { parameters: parameters ?? {} });
  }

  async getAccountReport(accountId: number, reportType: string, reportId: number): Promise<CanvasAccountReport> {
    return this.restGet<CanvasAccountReport>(`/accounts/${accountId}/reports/${reportType}/${reportId}`);
  }
}
