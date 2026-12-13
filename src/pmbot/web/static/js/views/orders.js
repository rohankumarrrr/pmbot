(() => {
  "use strict";

  const PM = window.PM;
  const { $, emptyState } = PM;

  const renderOrders = () => {
    const host = $("view-orders");
    if (!host || host.childElementCount) return;
    host.append(emptyState("Orders view coming next"));
  };

  PM.registerView("orders", { render: renderOrders });
})();
