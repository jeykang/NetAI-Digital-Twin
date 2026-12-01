/**
 * buildQuery — constructs the QueryContext that Superset sends to the backend.
 *
 * For now this is a pass-through: whatever the user configures in the control
 * panel is forwarded as-is.  Once the Databahn data source is wired in (either
 * as a Superset "database" connection or via a custom REST datasource), this
 * file should be updated to emit the right query shape.
 */
import { buildQueryContext, QueryFormData } from '@superset-ui/core';

export default function buildQuery(formData: QueryFormData) {
  return buildQueryContext(formData);
}
