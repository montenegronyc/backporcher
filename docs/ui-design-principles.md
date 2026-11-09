# UI Design Principles Reference

> Sourced from Figma's resource library. Use these principles when designing Backporcher's dashboard and interface components.

## Why UI Principles Matter

- **Enhances usability** — UI design principles help you set up signs users can follow towards their goals, one click, scroll, or interaction at a time.
- **Improves decision-making** — Clear and consistent principles give a structured framework for predicting user needs and making informed design choices.
- **Increases efficiency** — Aligning on principles at the start lifts cognitive load for designers and streamlines workflows. Teams with a design system complete objectives 34% faster.
- **Reduces cognitive load** — A well-designed interface simplifies tasks, reducing the mental effort required to complete user actions.

---

## The 7 Principles

### 1. Hierarchy

Help users recognize key information and distinguish it from less important elements at a glance.

**Visual cues to establish hierarchy:**
- **Font size and weight** — Large and bold fonts stand out, emphasizing important information and buttons.
- **Contrast** — Strategic use of contrasting colors directs users to key elements.
- **Spacing** — Thoughtful spacing shows users how different UI elements are related.

**Guidance:** Be intentional about what goes where on a screen, especially what users see first vs. what they scroll to see. Content hierarchy should reflect what the user cares about most.

### 2. Progressive Disclosure

Guide users through multi-step processes by providing the right amount of information to make clear choices at each step. Prioritize what to include in the UI and what to exclude — too many features can be overwhelming.

**Guidance:** Sequence features and flows to make the experience feel less overwhelming. Give users a way to orient themselves so they know where they are and how many steps remain.

### 3. Consistency

A good interface feels familiar from the first click. Design systems create familiarity through consistent patterns — when a button looks and works the same way throughout the product, users stop thinking about the interface and focus on their tasks.

**Guidance:** Continuity is increasingly important as users advance through a flow. Irregularities (e.g., a button that's suddenly bigger) add to cognitive load and create hesitancy. Have a good rationale when deviating from established patterns.

### 4. Contrast

Use contrast strategically to draw attention to important content or features.

**Examples:**
- A "delete account" button in red against a white background grabs attention and reinforces the destructive action.
- Secondary actions (like "keep account") use gray to avoid confusion.
- For critical information, introduce higher, more jarring contrast to command the user's attention.

### 5. Accessibility

Carefully contrast colors and luminosity to make designs distinctive and accessible to users with vision impairments (affecting more than 1 in 4 users worldwide).

**WCAG requirements to implement:**
- Provide alternative text for images
- Use appropriate padding rules
- Ensure compatibility with assistive technology
- Provide proper keyboard navigation
- Use sufficient contrast between foreground and background colors

### 6. Proximity

Things that belong together should stay together. Users naturally perceive elements that are close together as related, creating a more intuitive experience and natural user flow.

**Example:** Play, fast-forward, and rewind buttons sit on the same row because they all control video playback. The quit button lives separately to prevent accidental clicks.

### 7. Alignment

Clean lines make designs feel professional. A strong grid system establishes order and balance. Consistent alignment improves readability and creates predictability, making navigation easier.

---

## Pro Tips

1. **Apply perspective** — Position UI elements to guide users through a logical sequence of information and actions. Determine the user flow and adjust placement accordingly.
2. **Make it effortless** — Good interfaces feel invisible. Keep navigation consistent across pages, provide clear visual feedback for interactions, and add smart shortcuts like search where helpful.
3. **Apply shortcuts** — Speed up common tasks with keyboard shortcuts and quick-access tools.
4. **Conduct testing** — Watch how people use your interface. Regular testing catches problems early and ensures the design works for everyone.

---

## Applying to Backporcher's Dashboard

When designing or modifying the Backporcher tactical dashboard, map these principles to the existing design:

| Principle | Dashboard Application |
|-----------|----------------------|
| Hierarchy | Pipeline status (active tasks) should dominate; historical data is secondary |
| Progressive Disclosure | Fleet overview first, click into task detail for logs/timeline |
| Consistency | All status badges, buttons, and panels follow the same tactical theme patterns |
| Contrast | Active/error states use high contrast (cyan glow, red alerts); idle states are muted |
| Accessibility | Ensure sufficient contrast ratios on the dark tactical theme; keyboard nav for controls |
| Proximity | Group related controls (Approve/Hold/Reject together; metrics together) |
| Alignment | Use the grid system for panel layout; consistent spacing between sections |
