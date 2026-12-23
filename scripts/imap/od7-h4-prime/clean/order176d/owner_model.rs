impl Admission {
    /// Verify every registered workload contract and the declared CPU masks.
    /// The harness mask and both executable identities have already passed from_env.
    pub(super) fn validate_local_model(
        &self,
        phases: &[(&Block, &schedule::CellPlan<'_>)],
    ) -> Result<Value, String> {
        let expected_members: [String; 3] = match std::env::var_os(MEMBER_CPUS) {
            None => std::array::from_fn(|_| self.reference.cpu.harness.clone()),
            Some(raw) => raw
                .to_str()
                .ok_or("invalid model member CPU masks")?
                .split(';')
                .map(str::to_owned)
                .collect::<Vec<_>>()
                .try_into()
                .map_err(|_| "need three model member CPU masks")?,
        };
        if self.reference.cpu.members != expected_members {
            return Err("registered member CPU masks differ from controller input".into());
        }
        if phases.len() != self.reference.plans.len() {
            return Err("incomplete set of registered model phase contracts".into());
        }
        for (block, plan) in phases {
            if block.dispatch["grid_cpus"] != json!(self.reference.cpu.grid) {
                return Err("registered grid CPU masks differ from phase dispatch".into());
            }
            self.check_plan(block, plan)?;
        }
        Ok(self.stamp().attach(json!({
            "scope":"local_registered_model","synthetic":true,
            "diagnostic_only":true,"execution_authorized":false,"qualification":false,
            "build":self.reference.build,"cpu":self.reference.cpu,
            "cpu_scope":{"harness":"observed","members":"registered","grid":"registered"},
            "verified_phase_contracts":phases.len(),"passed":true
        })))
    }

    /// Apply native plan and owner validation to a marked synthetic snapshot.
    pub(super) fn model_boundary(
        &mut self,
        label: &str,
        placement: &schedule::Placement,
        phases: &[(&Block, &schedule::CellPlan<'_>)],
        sequence: u64,
        wrong_term: bool,
    ) -> Result<(), String> {
        let mut placement = placement.clone();
        if wrong_term {
            placement.leader.term += 1;
        }
        let observation = Observation {
            placement,
            leader_slot: self.reference.leader_slot,
            owners: self.reference.owners.clone(),
            pages: observation::model_pages(&self.reference.owners, sequence),
        };
        let plan_receipts: BTreeMap<_, _> = phases
            .iter()
            .map(|(block, plan)| {
                (
                    block.name.as_str(),
                    plan_contract(block, &self.reference.roster, plan),
                )
            })
            .collect();
        let detailed = phases
            .iter()
            .map(|(block, plan)| {
                json!({
                    "block":block,"plan_sha256":plan.digest(),
                    "contract":plan_receipts[block.name.as_str()].as_ref().ok()
                })
            })
            .collect::<Vec<_>>();
        let result = (|| {
            self.compare(&observation)?;
            for (name, plan) in &plan_receipts {
                self.compare_plan(name, plan.as_ref().map_err(Clone::clone)?)?;
            }
            Ok::<(), String>(())
        })();
        let observed: Result<&Observation, String> = Ok(&observation);
        let adapter_variants = [self.variant(); 3];
        let receipt = self.stamp().attach(json!({
            "scope":"local_registered_model","synthetic":true,"diagnostic_only":true,
            "execution_authorized":false,"qualification":false,
            "boundary":label,"label":label,"passed":result.is_ok(),
            "issue":result.as_ref().err(),"error":result.as_ref().err(),
            "observation":observed,"observation_source":"modeled_from_verified_reference",
            "adapter_variants":adapter_variants,
            "member_pids":[],"harness_pid":std::process::id(),
            "runtime":{"Err":"member runtime is not observed in the local model"},
            "plans":plan_receipts,"phases":detailed
        }));
        save(&self.output.join(format!("owners-{label}.json")), &receipt)?;
        result?;
        self.previous = Some(observation);
        Ok(())
    }
}
