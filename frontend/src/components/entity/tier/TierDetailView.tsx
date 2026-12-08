//components/entity/tier/TierDetailView.tsx

import React from "react";
import { EntityDetailView, renderAs, type DetailField } from "@/components/entity/EntityDetailView";
import { formatDateTime } from "@/app/lib/util";
import type { Tier_Input as Tier } from "@/api/models/Tier_Input";

export const detailFields: DetailField<Tier>[] = [
  { label: "Tier", field: "tier" },
  { label: "Name", field: "name" },
  { label: "Code", field: "code" },
  { label: "Description", field: "description", render: renderAs((value: string | null) => value || "-") },
  {
    label: "Usage Limit",
    field: "usage",
    render: renderAs((value: number | null) => value !== null ? value.toLocaleString() : "Unlimited")
  },
  {
    label: "Cost",
    field: "cost",
    render: renderAs((value: number | null) => value !== null ? `$${value.toFixed(2)}` : "-")
  },
  {
    label: "Active",
    field: "active",
    render: renderAs((value: boolean) => value ? "Yes" : "No")
  },
  {
    label: "Created At",
    field: "created_at",
    render: renderAs((value: string) => formatDateTime(value) || "-")
  },
  {
    label: "Created By",
    field: "created_by",
    render: renderAs((value: string | null) => value || "-")
  },
  {
    label: "Updated At",
    field: "updated_at",
    render: renderAs((value: string) => formatDateTime(value) || "-")
  },
  {
    label: "Updated By",
    field: "updated_by",
    render: renderAs((value: string | null) => value || "-")
  },
];

interface TierDetailViewProps {
  item: Tier;
  onEdit?: () => void;
  onDelete?: () => void;
  detailExtras?: (item: Tier) => React.ReactNode;
}

export default function TierDetailView({
  item,
  onEdit,
  onDelete,
  detailExtras,
}: TierDetailViewProps) {
  return (
    <EntityDetailView<Tier>
      item={item}
      fields={detailFields}
      onEdit={onEdit}
      onRemove={onDelete}
      detailExtras={detailExtras}
      modelName="Tier"
    />
  );
}
